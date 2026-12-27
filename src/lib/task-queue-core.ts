import { randomUUID } from "node:crypto"
import { resolve, relative, isAbsolute } from "node:path"
import { IngestCommitCoordinator } from "./ingest-commit-coordinator"
import { isLlmBlockedError } from "./ingest-llm-banner"
import { groupKey } from "./dedup-keys"
import {
  validateDedupMergePayload,
  validateReviewRebuildPayload,
  type DedupMergePayload,
  type IngestPayload,
} from "./task-payloads"
import type { IngestCommand, InboxCommandRecord, QueueTaskInput, TaskKind } from "./ingest-worker/protocol"

export type { TaskKind } from "./ingest-worker/protocol"

export interface QueueTask {
  id: string
  projectId: string
  kind: TaskKind
  /** Validated per-kind payload; persisted verbatim in the snapshot. */
  payload: unknown
  status: "pending" | "processing" | "done" | "failed" | "cancelled"
  addedAt: number
  error: string | null
  retryCount: number
  /** Consecutive lease-busy requeues; never consumes `retryCount`. */
  transientFails?: number
  retryAt?: number
  /** Per-kind result data (ingest: written file paths; rebuild: counts/failures). */
  result?: unknown
  completedAt?: number
  /** Restored dedup-merge backlog stays queued until explicitly released. */
  held?: boolean
  /** Legacy ingest cleanup intent; removed once the cleanup checkpoint lands. */
  needsCleanup?: boolean
}

export interface QueueSnapshot {
  version: 2
  revision: number
  projectId: string
  tasks: QueueTask[]
  paused: boolean
  userPaused: boolean
  blockedOnLlmConfig: boolean
  workerLimit: number
  appliedCommandIds: string[]
}

export interface TaskExecution {
  task: QueueTask
  signal: AbortSignal
  /** Persist an intermediate/final result and publish it to the queue view. */
  onResult: (result: unknown) => Promise<void>
  /** Ingest-only checkpoint after the legacy derived-data cleanup completes. */
  onCleanupComplete?: () => Promise<void>
  /** Ingest-only coordinated wiki commit turn. */
  runCommit?: <T>(operation: () => Promise<T>) => Promise<T>
}

export interface TaskKindHandler {
  /** Validate an enqueue payload; a failure rejects the whole batch. */
  validate(payload: unknown): void
  /** Optional canonicalization applied before storage (e.g. ingest path normalization). */
  normalize?(payload: unknown): unknown
  /** Scheduling mutex + enqueue idempotency key. */
  conflictKey(payload: unknown): string
  /** Ingest allows one queued rerun behind a processing task with the same key. */
  queueWhileRunning?: boolean
}

export type TaskExecutor = (execution: TaskExecution) => Promise<unknown>

export interface TaskQueueDependencies {
  persist: (snapshot: QueueSnapshot) => Promise<void>
  /** Executor registry keyed by task kind. */
  executors: Partial<Record<TaskKind, TaskExecutor>>
  /** Kind registry; defaults to the built-in handlers for this project. */
  handlers?: Record<TaskKind, TaskKindHandler>
  /** Refresh configuration and check credentials immediately before dispatch. */
  canExecute: () => Promise<boolean>
  /** Ingest-only cleanup before a completed row is rerun. */
  cleanup?: (task: QueueTask, signal: AbortSignal) => Promise<void>
  onDrain?: (signal: AbortSignal) => Promise<void>
  publish?: (snapshot: QueueSnapshot) => void
  onError?: (error: unknown) => void
  now?: () => number
  random?: () => number
}

export const MAX_RETRIES = 3

/**
 * Lease-busy failures retry on a short fixed delay without consuming the
 * real retry budget: the task has not started executing, so requeueing is
 * cheap. The streak cap only guards against a writer holding the project
 * lease forever.
 */
export const TRANSIENT_RETRY_MS = 2_500
export const MAX_TRANSIENT_RETRIES = 40

export function backoffDelayMs(attempt: number, random: () => number = Math.random): number {
  return Math.round(3_000 * 2 ** (attempt - 1) * (0.5 + random()))
}

function clampLimit(limit: number): number {
  return Number.isFinite(limit) ? Math.max(1, Math.min(8, Math.floor(limit))) : 1
}

const TASK_KINDS: Record<string, true> = {
  ingest: true,
  "review-rebuild": true,
  "dedup-merge": true,
}

function isTaskKind(value: unknown): value is TaskKind {
  return typeof value === "string" && TASK_KINDS[value] === true
}

function createSourcePathResolver(projectPath: string): (source: string) => string {
  const root = resolve(projectPath)
  return (source: string): string => {
    const path = relative(root, resolve(root, source.replace(/\\/g, "/")))
    if (!path || isAbsolute(path) || path === ".." || path.startsWith(`..${process.platform === "win32" ? "\\" : "/"}`)) {
      throw new Error(`Ingest source is outside project: ${source}`)
    }
    return path.replace(/\\/g, "/")
  }
}

/** Built-in per-kind validation + conflict-key registry bound to one project. */
export function createTaskKindHandlers(projectPath: string): Record<TaskKind, TaskKindHandler> {
  const sourcePath = createSourcePathResolver(projectPath)
  return {
    ingest: {
      queueWhileRunning: true,
      validate(payload) {
        if (typeof payload !== "object" || payload === null || Array.isArray(payload) || !("sourcePath" in payload)) {
          throw new Error("Invalid ingest task payload: sourcePath is required")
        }
        if (typeof payload.sourcePath !== "string") {
          throw new Error("Invalid ingest task payload: sourcePath is required")
        }
        sourcePath(payload.sourcePath)
        if (
          "folderContext" in payload
          && payload.folderContext !== undefined
          && payload.folderContext !== null
          && typeof payload.folderContext !== "string"
        ) {
          throw new Error("Invalid ingest task payload: folderContext must be a string")
        }
      },
      normalize(payload) {
        const ingest = payload as IngestPayload & { folderContext?: string | null }
        return { sourcePath: sourcePath(ingest.sourcePath), folderContext: ingest.folderContext ?? "" }
      },
      conflictKey(payload) {
        const source = (payload as IngestPayload).sourcePath
        return process.platform === "win32" ? source.toLowerCase() : source
      },
    },
    "review-rebuild": {
      validate: validateReviewRebuildPayload,
      conflictKey: () => "review-rebuild",
    },
    "dedup-merge": {
      validate: validateDedupMergePayload,
      conflictKey: (payload) => groupKey((payload as DedupMergePayload).group.slugs),
    },
  }
}

interface ActiveRun {
  kind: TaskKind
  conflictKey: string
  controller: AbortController
  completion: Promise<void>
  release: () => void
}

/** One isolated project state machine. No selected-project or UI state exists here. */
export class TaskQueueCore {
  private tasks: QueueTask[] = []
  private revision = 0
  private paused = false
  private blocked = false
  private limit = 1
  private applied = new Set<string>()
  private active = new Map<string, ActiveRun>()
  private commits = new IngestCommitCoordinator()
  private mutations: Promise<unknown> = Promise.resolve()
  private scheduling: Promise<void> | undefined
  private retryTimer: ReturnType<typeof setTimeout> | undefined
  private stopping = false
  private processedSinceDrain = false
  private drain: { controller: AbortController; completion: Promise<void> } | undefined
  private cleanupController: AbortController | undefined
  private fatal: unknown
  private now: () => number
  private handlers: Record<TaskKind, TaskKindHandler>

  constructor(
    readonly project: { id: string; path: string },
    private dependencies: TaskQueueDependencies,
  ) {
    this.now = dependencies.now ?? Date.now
    this.handlers = dependencies.handlers ?? createTaskKindHandlers(project.path)
  }

  private handlerFor(kind: TaskKind): TaskKindHandler {
    const handler = this.handlers[kind]
    if (!handler) throw new Error(`Unknown task kind: ${kind}`)
    return handler
  }

  private normalizePayload(kind: TaskKind, payload: unknown): unknown {
    const handler = this.handlerFor(kind)
    handler.validate(payload)
    return handler.normalize ? handler.normalize(payload) : payload
  }

  private conflictKey(task: Pick<QueueTask, "kind" | "payload">): string {
    return this.handlerFor(task.kind).conflictKey(task.payload)
  }

  restore(saved: unknown): void {
    if (saved == null) return
    const data: Record<string, unknown> = Array.isArray(saved) ? { tasks: saved } : saved as Record<string, unknown>
    if (!data || !Array.isArray(data.tasks)) throw new Error("Invalid ingest queue snapshot")
    if (data.tasks.some((task) => !task || typeof task !== "object")) {
      throw new Error("Invalid ingest task in queue snapshot")
    }
    this.tasks = (data.tasks as Record<string, unknown>[])
      .filter((task) => !task.projectId || task.projectId === this.project.id)
      .filter((task) => task.status !== "done")
      .map((task) => this.restoreTask(task))
    this.revision = typeof data.revision === "number" ? data.revision : 0
    const userPaused = typeof data.userPaused === "boolean" ? data.userPaused : undefined
    this.paused = userPaused ?? (typeof data.paused === "boolean" ? data.paused : false)
    this.limit = clampLimit(typeof data.workerLimit === "number" ? data.workerLimit : 1)
    this.applied = new Set(
      Array.isArray(data.appliedCommandIds)
        ? data.appliedCommandIds.filter((id): id is string => typeof id === "string")
        : [],
    )
  }

  private restoreTask(raw: Record<string, unknown>): QueueTask {
    const status = raw.status
    if (
      typeof raw.id !== "string"
      || (status !== "pending" && status !== "processing" && status !== "failed" && status !== "cancelled")
    ) {
      throw new Error("Invalid ingest task in queue snapshot")
    }
    const legacy = raw.kind === undefined
    if (!legacy && !isTaskKind(raw.kind)) throw new Error("Invalid ingest task in queue snapshot")
    const kind: TaskKind = legacy ? "ingest" : raw.kind as TaskKind
    let payload: unknown
    if (legacy) {
      if (typeof raw.sourcePath !== "string") throw new Error("Invalid ingest task in queue snapshot")
      payload = {
        sourcePath: raw.sourcePath,
        folderContext: typeof raw.folderContext === "string" ? raw.folderContext : "",
      }
    } else {
      payload = raw.payload
    }
    const normalized = this.normalizePayload(kind, payload)
    const normalizedStatus = status === "processing" ? "pending" : status
    const task: QueueTask = {
      id: raw.id,
      projectId: this.project.id,
      kind,
      payload: normalized,
      status: normalizedStatus,
      addedAt: typeof raw.addedAt === "number" ? raw.addedAt : this.now(),
      error: typeof raw.error === "string" ? raw.error : null,
      retryCount: typeof raw.retryCount === "number" ? raw.retryCount : 0,
    }
    if (typeof raw.transientFails === "number") task.transientFails = raw.transientFails
    if (typeof raw.retryAt === "number") task.retryAt = raw.retryAt
    if (typeof raw.completedAt === "number") task.completedAt = raw.completedAt
    if (raw.result !== undefined) task.result = raw.result
    if (typeof raw.needsCleanup === "boolean") task.needsCleanup = raw.needsCleanup
    // Restored dedup-merge backlog never auto-runs, regardless of source
    // (v2 snapshot or legacy dedup-queue.json import).
    if (kind === "dedup-merge" && normalizedStatus === "pending") task.held = true
    else if (raw.held === true) task.held = true
    return task
  }

  snapshot(): QueueSnapshot {
    return structuredClone({
      version: 2 as const,
      projectId: this.project.id,
      revision: this.revision,
      tasks: this.tasks,
      paused: this.paused || this.blocked,
      userPaused: this.paused,
      blockedOnLlmConfig: this.blocked,
      workerLimit: this.limit,
      appliedCommandIds: [...this.applied],
    })
  }

  private serialize<T>(operation: () => Promise<T>): Promise<T> {
    const result = this.mutations.then(async () => {
      if (this.fatal) throw this.fatal
      return operation()
    })
    this.mutations = result.catch(() => {})
    return result
  }

  private async save(): Promise<void> {
    this.revision += 1
    const snapshot = this.snapshot()
    try {
      // Completed rows are session-only; command receipts survive the same atomic commit.
      await this.dependencies.persist({ ...snapshot, tasks: snapshot.tasks.filter((task) => task.status !== "done") })
    } catch (error) {
      this.fatal = error
      this.stopping = true
      for (const run of this.active.values()) run.controller.abort()
      throw error
    }
    try { this.dependencies.publish?.(snapshot) }
    catch (error) { this.reportError(error) }
  }

  async applyCommand(record: InboxCommandRecord): Promise<void> {
    let drain: Promise<void>[] = []
    await this.serialize(async () => {
      if (this.applied.has(record.commandId)) return
      const command = record.command
      if (command.type === "reingest") {
        const task = this.tasks.find((candidate) => candidate.id === command.taskId)
        if (task?.kind === "ingest" && task.status === "done") {
          if (!this.dependencies.cleanup) throw new Error("Ingest rerun cleanup is unavailable")
          const controller = new AbortController()
          this.cleanupController = controller
          try { await this.dependencies.cleanup(structuredClone(task), controller.signal) }
          finally { this.cleanupController = undefined }
          if (controller.signal.aborted) throw new Error("Ingest cancelled")
        }
      }
      this.apply(record.command)
      if (["pause", "cancel", "cancelAll", "remove"].includes(command.type)) {
        drain = [...this.active.entries()]
          .filter(([id]) => !("taskIds" in command) || command.taskIds.includes(id))
          .map(([, run]) => run.completion)
        if (this.drain) {
          this.drain.controller.abort()
          drain.push(this.drain.completion)
        }
        // Publish the user-visible state immediately: the receipt below stays
        // a write-drain barrier (appliedCommandIds still withholds until the
        // aborted pipeline has released its writes), but the dock must not
        // wait out the abort unwind of every active run before it can show
        // the cancelled rows. Nothing to drain → the post-drain save fires
        // right away anyway, so skip the extra revision bump.
        if (drain.length) await this.save()
      }
    })
    // A receipt for destructive commands is a write-drain barrier, not merely an abort receipt.
    await Promise.all(drain)
    await this.serialize(async () => {
      if (this.applied.has(record.commandId)) return
      this.applied.add(record.commandId)
      await this.save()
    })
  }

  /** Clears the legacy per-task LLM banner on every pending row. Returns
   *  whether anything changed. Only `error` is touched: retry budget, backoff
   *  deadline and queue order all stay as they are. */
  private sweepLlmBanners(): boolean {
    let changed = false
    for (const task of this.tasks) {
      if (task.status === "pending" && isLlmBlockedError(task.error)) {
        task.error = null
        changed = true
      }
    }
    return changed
  }

  private resetTask(task: QueueTask): void {
    task.status = "pending"
    task.error = null
    task.retryCount = 0
    delete task.transientFails
    delete task.retryAt
    delete task.completedAt
    delete task.held
    delete task.result
  }

  private cancel(task: QueueTask): void {
    if (task.status !== "pending" && task.status !== "processing") return
    task.status = "cancelled"
    task.error = null
    delete task.retryAt
    delete task.held
    this.active.get(task.id)?.controller.abort()
  }

  private enqueueTask(input: QueueTaskInput): void {
    if (!isTaskKind(input.kind)) throw new Error(`Unknown task kind: ${String(input.kind)}`)
    const handler = this.handlerFor(input.kind)
    const payload = this.normalizePayload(input.kind, input.payload)
    const key = handler.conflictKey(payload)
    const matches = (task: QueueTask) => task.kind === input.kind && this.conflictKey(task) === key
    const existing = this.tasks.find((task) => matches(task) && ["pending", "failed", "cancelled"].includes(task.status))
    const processing = this.tasks.find((task) => matches(task) && task.status === "processing")
    this.tasks = this.tasks.filter((task) => task.status !== "done" || !matches(task))
    if (existing) {
      existing.payload = payload
      this.resetTask(existing)
      return
    }
    // Single-flight kinds (review-rebuild, dedup-merge group) ignore an enqueue
    // while the same conflict key is already running.
    if (processing && !handler.queueWhileRunning) return
    if (this.tasks.every((task) => task.status === "done") && !this.active.size) this.tasks = []
    this.tasks.push({
      id: input.id && !this.tasks.some((task) => task.id === input.id) ? input.id : randomUUID(),
      projectId: this.project.id,
      kind: input.kind,
      payload,
      status: "pending",
      addedAt: this.now(),
      error: null,
      retryCount: 0,
    })
  }

  private apply(command: IngestCommand): void {
    const selected = (ids: string[]) => this.tasks.filter((task) => ids.includes(task.id))
    switch (command.type) {
      case "enqueue":
        // Validate the entire batch before changing state.
        for (const task of command.tasks) {
          if (!isTaskKind(task.kind)) throw new Error(`Unknown task kind: ${String(task.kind)}`)
          this.handlerFor(task.kind).validate(task.payload)
        }
        command.tasks.forEach((task) => this.enqueueTask(task))
        break
      case "cancel":
      case "cancelAll": {
        const tasks = command.type === "cancel" ? selected(command.taskIds) : this.tasks
        tasks.forEach((task) => this.cancel(task))
        if (!this.tasks.some((task) => task.status === "pending" || task.status === "processing")) this.paused = false
        break
      }
      case "retry":
        selected(command.taskIds).forEach((task) => {
          if (task.status === "failed" || task.status === "cancelled") {
            this.resetTask(task)
          } else if (task.status === "pending" && task.held) {
            delete task.held
            delete task.retryAt
            if (isLlmBlockedError(task.error)) task.error = null
          } else if (task.status === "pending" && isLlmBlockedError(task.error)) {
            // Legacy banner: clear only the error so retryCount/retryAt survive.
            task.error = null
          }
        })
        break
      case "retryAllFailed":
        this.tasks.filter((task) => task.status === "failed").forEach((task) => this.resetTask(task))
        break
      case "clearHeld":
        this.tasks.forEach((task) => {
          if (task.kind !== "dedup-merge" || !task.held) return
          delete task.held
          delete task.retryAt
        })
        break
      case "reingest": {
        const task = this.tasks.find((candidate) => candidate.id === command.taskId)
        if (task && task.kind === "ingest" && ["done", "failed", "cancelled"].includes(task.status)) {
          if (task.status === "done") this.tasks = this.tasks.filter((candidate) => candidate !== task)
          this.enqueueTask({ kind: "ingest", payload: task.payload })
        }
        break
      }
      case "move": {
        const index = this.tasks.findIndex((task) => task.id === command.taskId)
        if (index >= 0 && this.tasks[index].kind === "ingest" && this.tasks[index].status === "pending") {
          const target = Math.max(0, Math.min(this.tasks.length - 1, command.toIndex))
          if (this.tasks[target].status === "pending") {
            ;[this.tasks[index], this.tasks[target]] = [this.tasks[target], this.tasks[index]]
          }
        }
        break
      }
      case "remove": {
        const removable = selected(command.taskIds).filter((task) => task.kind === "ingest")
        removable.forEach((task) => this.cancel(task))
        this.tasks = this.tasks.filter((task) => !removable.includes(task))
        break
      }
      case "clearCompleted":
        this.tasks = this.tasks.filter((task) => task.status === "pending" || task.status === "processing" || this.active.has(task.id))
        break
      case "pause":
        this.paused = true
        for (const [id, run] of this.active) {
          const task = this.tasks.find((candidate) => candidate.id === id)
          if (task?.status === "processing") task.status = "pending"
          run.controller.abort()
        }
        break
      case "resume": this.paused = false; this.blocked = false; break
      case "setLimit": this.limit = clampLimit(command.n); break
      case "reloadConfig": this.blocked = false; break
    }
  }

  /** Safe to call after every inbox/config tick; dispatch never overlaps itself. */
  kick(): Promise<void> {
    if (!this.scheduling) {
      this.scheduling = this.schedule().finally(() => { this.scheduling = undefined })
    }
    return this.scheduling
  }

  private hasConflictingRun(task: QueueTask): boolean {
    const key = this.conflictKey(task)
    return [...this.active.values()].some((run) => run.kind === task.kind && run.conflictKey === key)
  }

  private async schedule(): Promise<void> {
    clearTimeout(this.retryTimer)
    if (this.drain && this.tasks.some((task) => task.status === "pending" && !task.held)) {
      this.drain.controller.abort()
      await this.drain.completion
    }
    let ready: boolean | undefined
    while (!this.stopping && !this.paused && this.active.size < this.limit) {
      const now = this.now()
      if (this.tasks.some((task) => task.status === "pending" && !task.held && (task.retryAt ?? 0) > now)) break
      const task = this.tasks.find((candidate) => candidate.status === "pending"
        && !candidate.held && !this.active.has(candidate.id)
        && (candidate.retryAt ?? 0) <= now && !this.hasConflictingRun(candidate))
      if (!task) break
      ready = await this.dependencies.canExecute()
      await this.serialize(async () => {
        let changed = false
        if (this.blocked !== !ready) { this.blocked = !ready; changed = true }
        // The worker never writes the legacy per-task banner; drop any left by
        // old snapshots once an LLM is available, keeping the retry budget.
        if (ready && this.sweepLlmBanners()) changed = true
        const dispatch = ready && !this.stopping && !this.paused && task.status === "pending" && !task.held
          && this.tasks.includes(task) && this.active.size < this.limit && !this.hasConflictingRun(task)
        if (dispatch) {
          task.status = "processing"
          task.error = null
          delete task.retryAt
          delete task.result
          changed = true
        }
        if (changed) await this.save()
        if (!dispatch) return
        const controller = new AbortController()
        const reservation = task.kind === "ingest" ? this.commits.reserve() : undefined
        const runCommit = reservation
          ? <T>(operation: () => Promise<T>) => reservation.runCommit(async () => {
              if (controller.signal.aborted) throw new Error("Ingest cancelled")
              return operation()
            })
          : undefined
        const run: ActiveRun = {
          kind: task.kind,
          conflictKey: this.conflictKey(task),
          controller,
          release: reservation?.release ?? (() => {}),
          completion: Promise.resolve(),
        }
        this.active.set(task.id, run)
        run.completion = this.run(task, run, runCommit)
      })
      if (!ready) break
    }
    // A queue whose only pending rows are backing off never reaches the config
    // check above, yet those rows can still carry legacy banners. Judge once
    // more only in that case, so a pass never calls canExecute() twice.
    if (ready === undefined && !this.stopping && !this.paused
      && this.tasks.some((task) => task.status === "pending" && isLlmBlockedError(task.error))) {
      const available = await this.dependencies.canExecute()
      await this.serialize(async () => {
        let changed = false
        if (this.blocked !== !available) { this.blocked = !available; changed = true }
        if (available && this.sweepLlmBanners()) changed = true
        if (changed) await this.save()
      })
    }
    const retryAt = this.tasks.filter((task) => task.status === "pending"
      && !task.held && !this.active.has(task.id))
      .map((task) => task.retryAt ?? 0).filter((at) => at > this.now())
    if (retryAt.length && !this.stopping && !this.paused) {
      this.retryTimer = setTimeout(() => { void this.kick().catch(this.reportError) }, Math.min(...retryAt) - this.now())
    }
    if (!this.stopping && !this.paused && !this.blocked && !this.active.size && !this.drain
      && this.processedSinceDrain && !this.tasks.some((task) => task.status === "pending" && !task.held)) {
      this.processedSinceDrain = false
      if (this.dependencies.onDrain) {
        const controller = new AbortController()
        const drain = { controller, completion: Promise.resolve() }
        this.drain = drain
        drain.completion = this.dependencies.onDrain(controller.signal).catch(this.reportError)
          .finally(() => { if (this.drain === drain) this.drain = undefined })
      }
    }
  }

  private reportError = (error: unknown): void => { this.dependencies.onError?.(error) }

  private async run(
    task: QueueTask,
    run: ActiveRun,
    runCommit: TaskExecution["runCommit"],
  ): Promise<void> {
    let result: unknown
    let failure: unknown
    const onResult = (partial: unknown) => this.serialize(async () => {
      if (!this.tasks.includes(task)) return
      task.result = partial
      await this.save()
    })
    try {
      const executor = this.dependencies.executors[task.kind]
      if (!executor) {
        throw Object.assign(new Error(`No executor registered for task kind: ${task.kind}`), { nonRetryable: true })
      }
      const execution: TaskExecution = {
        task: structuredClone(task),
        signal: run.controller.signal,
        onResult,
        ...(task.kind === "ingest" ? {
          onCleanupComplete: () => this.serialize(async () => {
            delete task.needsCleanup
            await this.save()
          }),
          runCommit,
        } : {}),
      }
      result = await executor(execution)
    } catch (error) { failure = error }
    try {
      await this.serialize(async () => {
        if (!this.tasks.includes(task)) return
        if (this.stopping) {
          if (task.status === "processing") task.status = "pending"
        } else if (task.status === "processing") {
          if (!failure) {
            if (run.controller.signal.aborted) {
              // Aborted without a recorded failure (e.g. a lease-loss abort
              // racing completion): requeue cheaply instead of sticking in
              // "processing" until the next restart.
              task.status = "pending"
              task.error = null
            } else {
              task.status = "done"
              this.processedSinceDrain = true
              task.error = null
              delete task.transientFails
              if (result !== undefined) task.result = result
              task.completedAt = this.now()
            }
          } else {
            delete task.result
            task.error = failure instanceof Error ? failure.message : String(failure)
            const transient = (failure as { transient?: boolean }).transient === true
            if (transient) {
              const streak = (task.transientFails ?? 0) + 1
              if (streak > MAX_TRANSIENT_RETRIES) {
                task.status = "failed"
              } else {
                // Lease busy: another writer holds the project lease. Retry
                // shortly without burning the permanent-failure budget.
                task.status = "pending"
                task.transientFails = streak
                task.retryAt = this.now() + TRANSIENT_RETRY_MS
              }
            } else if ((failure as { nonRetryable?: boolean })?.nonRetryable || task.retryCount >= MAX_RETRIES) {
              task.status = "failed"
            } else {
              task.status = "pending"
              task.retryCount += 1
              delete task.transientFails
              task.retryAt = this.now() + backoffDelayMs(task.retryCount, this.dependencies.random)
            }
          }
        }
        await this.save()
      })
    } catch (error) { this.reportError(error) }
    finally {
      run.release()
      this.active.delete(task.id)
      if (!this.stopping) void this.kick().catch(this.reportError)
    }
  }

  async shutdown(): Promise<void> {
    this.stopping = true
    this.cleanupController?.abort()
    this.drain?.controller.abort()
    clearTimeout(this.retryTimer)
    await this.scheduling?.catch(this.reportError)
    for (const run of this.active.values()) run.controller.abort()
    await Promise.all([...this.active.values()].map((run) => run.completion))
    await this.drain?.completion
    await this.mutations
    if (this.fatal) throw this.fatal
  }
}
