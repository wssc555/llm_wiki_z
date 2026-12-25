import { randomUUID } from "node:crypto"
import { resolve, relative, isAbsolute } from "node:path"
import { IngestCommitCoordinator } from "./ingest-commit-coordinator"
import { isLlmBlockedError } from "./ingest-llm-banner"
import type { IngestCommand, InboxCommandRecord } from "./ingest-worker/protocol"

export interface IngestTask {
  id: string
  projectId: string
  sourcePath: string
  folderContext: string
  status: "pending" | "processing" | "done" | "failed" | "cancelled"
  addedAt: number
  error: string | null
  retryCount: number
  /** Consecutive lease-busy requeues; never consumes `retryCount`. */
  transientFails?: number
  retryAt?: number
  writtenFiles?: string[]
  completedAt?: number
  needsCleanup?: boolean
}

export interface QueueSnapshot {
  version: 1
  revision: number
  projectId: string
  tasks: IngestTask[]
  paused: boolean
  userPaused: boolean
  blockedOnLlmConfig: boolean
  workerLimit: number
  appliedCommandIds: string[]
}

export interface IngestExecution {
  task: IngestTask
  signal: AbortSignal
  onFileWritten: (path: string) => void
  onCleanupComplete: () => Promise<void>
  runCommit: <T>(operation: () => Promise<T>) => Promise<T>
}

export interface IngestQueueDependencies {
  persist: (snapshot: QueueSnapshot) => Promise<void>
  execute: (execution: IngestExecution) => Promise<string[]>
  /** Refresh configuration and check credentials immediately before dispatch. */
  canExecute: () => Promise<boolean>
  cleanup?: (task: IngestTask, signal: AbortSignal) => Promise<void>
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

interface ActiveRun {
  sourcePath: string
  controller: AbortController
  completion: Promise<void>
  release: () => void
}

/** One isolated project state machine. No selected-project or UI state exists here. */
export class IngestQueueCore {
  private tasks: IngestTask[] = []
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

  constructor(
    readonly project: { id: string; path: string },
    private dependencies: IngestQueueDependencies,
  ) {
    this.now = dependencies.now ?? Date.now
  }

  restore(saved: unknown): void {
    if (saved == null) return
    const data: Partial<QueueSnapshot> = Array.isArray(saved) ? { tasks: saved } : saved as Partial<QueueSnapshot>
    if (!data || !Array.isArray(data.tasks)) throw new Error("Invalid ingest queue snapshot")
    if (data.tasks.some((task) => !task || typeof task !== "object")) {
      throw new Error("Invalid ingest task in queue snapshot")
    }
    this.tasks = data.tasks.filter((task) => !task.projectId || task.projectId === this.project.id)
      .filter((task) => task.status !== "done")
      .map((task) => {
        if (!task || typeof task.id !== "string" || typeof task.sourcePath !== "string"
          || !["pending", "processing", "failed", "cancelled"].includes(task.status)) {
          throw new Error("Invalid ingest task in queue snapshot")
        }
        return {
          ...task,
          projectId: this.project.id,
          sourcePath: this.sourcePath(task.sourcePath),
          folderContext: task.folderContext || "",
          retryCount: task.retryCount || 0,
          status: task.status === "processing" ? "pending" as const : task.status,
        }
      })
    this.revision = data.revision ?? 0
    this.paused = data.userPaused ?? data.paused ?? false
    this.limit = clampLimit(data.workerLimit ?? 1)
    this.applied = new Set(data.appliedCommandIds ?? [])
  }

  snapshot(): QueueSnapshot {
    return structuredClone({
      version: 1 as const,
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

  private sourcePath(source: string): string {
    const root = resolve(this.project.path)
    const path = relative(root, resolve(root, source.replace(/\\/g, "/")))
    if (!path || isAbsolute(path) || path === ".." || path.startsWith(`..${process.platform === "win32" ? "\\" : "/"}`)) {
      throw new Error(`Ingest source is outside project: ${source}`)
    }
    return path.replace(/\\/g, "/")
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
        const task = this.tasks.find((task) => task.id === command.taskId)
        if (task?.status === "done") {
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

  private resetTask(task: IngestTask): void {
    task.status = "pending"
    task.error = null
    task.retryCount = 0
    delete task.transientFails
    delete task.retryAt
    delete task.completedAt
    delete task.writtenFiles
  }

  private cancel(task: IngestTask): void {
    if (task.status !== "pending" && task.status !== "processing") return
    task.status = "cancelled"
    task.error = null
    delete task.retryAt
    this.active.get(task.id)?.controller.abort()
  }

  private enqueue(source: string, folderContext = "", requestedId?: string): void {
    const sourcePath = this.sourcePath(source)
    const sameSource = (task: IngestTask) => process.platform === "win32"
      ? task.sourcePath.toLowerCase() === sourcePath.toLowerCase()
      : task.sourcePath === sourcePath
    const existing = this.tasks.find((task) => sameSource(task)
      && ["pending", "failed", "cancelled"].includes(task.status))
    this.tasks = this.tasks.filter((task) => task.status !== "done" || !sameSource(task))
    if (existing) {
      existing.folderContext = folderContext || existing.folderContext
      this.resetTask(existing)
      return
    }
    if (this.tasks.every((task) => task.status === "done") && !this.active.size) this.tasks = []
    this.tasks.push({
      id: requestedId && !this.tasks.some((task) => task.id === requestedId) ? requestedId : randomUUID(),
      projectId: this.project.id, sourcePath, folderContext,
      status: "pending", addedAt: this.now(), error: null, retryCount: 0,
    })
  }

  private apply(command: IngestCommand): void {
    const selected = (ids: string[]) => this.tasks.filter((task) => ids.includes(task.id))
    switch (command.type) {
      case "enqueue":
        // Validate the entire batch before changing state.
        command.tasks.forEach((task) => this.sourcePath(task.sourcePath))
        command.tasks.forEach((task) => this.enqueue(task.sourcePath, task.folderContext ?? "", task.id))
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
          } else if (task.status === "pending" && isLlmBlockedError(task.error)) {
            // Legacy banner: clear only the error so retryCount/retryAt survive.
            task.error = null
          }
        })
        break
      case "retryAllFailed":
        this.tasks.filter((task) => task.status === "failed").forEach((task) => this.resetTask(task))
        break
      case "reingest": {
        const task = this.tasks.find((candidate) => candidate.id === command.taskId)
        if (task && ["done", "failed", "cancelled"].includes(task.status)) {
          if (task.status === "done") this.tasks = this.tasks.filter((candidate) => candidate !== task)
          this.enqueue(task.sourcePath, task.folderContext)
        }
        break
      }
      case "move": {
        const index = this.tasks.findIndex((task) => task.id === command.taskId)
        if (index >= 0 && this.tasks[index].status === "pending") {
          const target = Math.max(0, Math.min(this.tasks.length - 1, command.toIndex))
          if (this.tasks[target].status === "pending") {
            ;[this.tasks[index], this.tasks[target]] = [this.tasks[target], this.tasks[index]]
          }
        }
        break
      }
      case "remove":
        selected(command.taskIds).forEach((task) => this.cancel(task))
        this.tasks = this.tasks.filter((task) => !command.taskIds.includes(task.id))
        break
      case "clearCompleted":
        this.tasks = this.tasks.filter((task) => task.status === "pending" || task.status === "processing" || this.active.has(task.id))
        break
      case "pause":
        this.paused = true
        for (const [id, run] of this.active) {
          const task = this.tasks.find((task) => task.id === id)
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

  private async schedule(): Promise<void> {
    clearTimeout(this.retryTimer)
    if (this.drain && this.tasks.some((task) => task.status === "pending")) {
      this.drain.controller.abort()
      await this.drain.completion
    }
    let ready: boolean | undefined
    while (!this.stopping && !this.paused && this.active.size < this.limit) {
      if (this.tasks.some((task) => task.status === "pending" && (task.retryAt ?? 0) > this.now())) break
      const task = this.tasks.find((candidate) => candidate.status === "pending"
        && !this.active.has(candidate.id) && (candidate.retryAt ?? 0) <= this.now()
        && ![...this.active.values()].some((run) => this.sameSource(run.sourcePath, candidate.sourcePath)))
      if (!task) break
      ready = await this.dependencies.canExecute()
      await this.serialize(async () => {
        let changed = false
        if (this.blocked !== !ready) { this.blocked = !ready; changed = true }
        // The worker never writes the legacy per-task banner; drop any left by
        // old snapshots once an LLM is available, keeping the retry budget.
        if (ready && this.sweepLlmBanners()) changed = true
        const dispatch = ready && !this.stopping && !this.paused && task.status === "pending"
          && this.tasks.includes(task) && this.active.size < this.limit
        if (dispatch) {
          task.status = "processing"
          task.error = null
          delete task.retryAt
          changed = true
        }
        if (changed) await this.save()
        if (!dispatch) return
        const controller = new AbortController()
        const reservation = this.commits.reserve()
        const run: ActiveRun = { sourcePath: task.sourcePath, controller, release: reservation.release, completion: Promise.resolve() }
        this.active.set(task.id, run)
        run.completion = this.run(task, run, reservation.runCommit)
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
    const retryAt = this.tasks.filter((task) => task.status === "pending" && !this.active.has(task.id))
      .map((task) => task.retryAt ?? 0).filter((at) => at > this.now())
    if (retryAt.length && !this.stopping && !this.paused) {
      this.retryTimer = setTimeout(() => { void this.kick().catch(this.reportError) }, Math.min(...retryAt) - this.now())
    }
    if (!this.stopping && !this.paused && !this.blocked && !this.active.size && !this.drain
      && this.processedSinceDrain && !this.tasks.some((task) => task.status === "pending")) {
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

  private sameSource(first: string, second: string): boolean {
    return process.platform === "win32" ? first.toLowerCase() === second.toLowerCase() : first === second
  }

  private reportError = (error: unknown): void => { this.dependencies.onError?.(error) }

  private async run(task: IngestTask, run: ActiveRun, runCommit: IngestExecution["runCommit"]): Promise<void> {
    const written = new Set<string>()
    let files: string[] = []
    let failure: unknown
    try {
      files = await this.dependencies.execute({
        task: structuredClone(task), signal: run.controller.signal,
        onFileWritten: (path) => written.add(path),
        onCleanupComplete: () => this.serialize(async () => {
          delete task.needsCleanup
          await this.save()
        }),
        runCommit: (operation) => runCommit(async () => {
          if (run.controller.signal.aborted) throw new Error("Ingest cancelled")
          return operation()
        }),
      })
      if (!files.length) throw new Error("Ingest produced no output files")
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
              task.writtenFiles = [...new Set([...files, ...written])]
              task.completedAt = this.now()
            }
          } else {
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
