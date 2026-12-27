import { join } from "node:path"
import type { WikiProject, FileNode } from "@/types/wiki"
import type { ScheduledImportConfig, SourceWatchConfig } from "@/stores/wiki-store"
import type { WikiState } from "@/stores/wiki-store"
import { TaskQueueCore, createTaskKindHandlers, type TaskKind, type TaskExecutor } from "@/lib/task-queue-core"
import { hasUsableLlm } from "@/lib/has-usable-llm"
import { normalizeSourceWatchConfig } from "@/lib/source-watch-config"
import { isIngestableSourcePath } from "./source-path"
import { readJsonSafe, writeJsonAtomic } from "./atomic-json"
import { requestJson, postJson, WorkerSessionExpired, workerIdentity } from "./client"
import { waitInboxNotification } from "./transport"
import { projectRuntimeState, type PersistedState } from "./config"
import { executeIngest, cleanupIngestSource, sweepIngestReviews } from "./pipeline"
import { createWorkerExecutors } from "./executors"
import { cleanupSource } from "./source-cleanup"
import { acquireProjectLease, isLeaseBusy } from "./lease"
import { pipelineContext } from "./context"
import { withProjectLock } from "@/lib/project-mutex"
import { createScheduledImportScheduler } from "./scheduled-import"
import { isNotFound } from "@/lib/http-errors"
import { loadLegacyDedupQueue, mergeLegacySnapshot, type LegacyDedupImport } from "./legacy-import"
import type { InboxCommandRecord, WorkerEvent, IngestCommand } from "./protocol"

export interface WorkerRuntimeDependencies {
  requestJson: typeof requestJson
  postJson: typeof postJson
  execute: typeof executeIngest
  cleanup: typeof cleanupIngestSource
  sweep: typeof sweepIngestReviews
  readSnapshot: typeof readJsonSafe
  writeSnapshot: typeof writeJsonAtomic
  importLegacyDedup: (
    projectPath: string,
    existingSnapshot: unknown,
  ) => Promise<LegacyDedupImport | null>
  logError: (error: unknown) => void
}

interface ProjectContext {
  project: WikiProject
  core: TaskQueueCore
  inboxCorrupt: boolean
  error?: string
  commands: Map<string, { completion: Promise<void>; done: boolean; error?: unknown }>
}

/** Backoff ceiling; stays below the server's 15s worker heartbeat TTL. */
export const MAX_IDLE_POLL_INTERVAL_MS = 10_000

const defaults: WorkerRuntimeDependencies = {
  requestJson, postJson, execute: executeIngest, readSnapshot: readJsonSafe,
  cleanup: cleanupIngestSource, sweep: sweepIngestReviews,
  writeSnapshot: writeJsonAtomic, importLegacyDedup: loadLegacyDedupQueue,
  logError: (error) => console.error("[ingest-worker]", error),
}

/** Global process lifecycle; all mutable queue state remains project-scoped. */
export class IngestWorkerRuntime {
  private dependencies: WorkerRuntimeDependencies
  private projects = new Map<string, ProjectContext>()
  private state: PersistedState = {}
  private stopping = false
  private tickPromise: Promise<boolean> | undefined
  private wake: (() => void) | undefined
  private inboxNotifyVersion = 0
  private eventQueue = new Map<string, WorkerEvent>()
  private eventSequence = 0
  private eventFlushPromise: Promise<void> | undefined
  private traceFlushTimer: ReturnType<typeof setTimeout> | undefined
  private fatal: unknown
  private scheduler: ReturnType<typeof createScheduledImportScheduler>
  private schedulerRun: Promise<void> | undefined

  constructor(dependencies: Partial<WorkerRuntimeDependencies> = {}) {
    this.dependencies = { ...defaults, ...dependencies }
    this.scheduler = this.createScheduler()
  }

  private async config(): Promise<void> {
    const config = await this.dependencies.requestJson<{
      state: PersistedState; configRevision: number; shutdown?: boolean
    }>("/ingest/config")
    if (config.shutdown) { this.stop(); return }
    this.state = config.state
  }

  private emit = (event: WorkerEvent): void => {
    const taskId = String(event.payload.taskId ?? "")
    const projectId = String(event.payload.projectId ?? "")
    const key = `${event.name}:${projectId}:${taskId}`
    this.eventQueue.set(key, { ...event, ts: Date.now() / 1_000 })
    if (event.name === "ingest://trace" && !this.stopping && !this.traceFlushTimer) {
      this.traceFlushTimer = setTimeout(() => {
        this.traceFlushTimer = undefined
        void this.flushEvents().catch(this.dependencies.logError)
      }, 200)
    }
  }

  private async flushEvents(): Promise<void> {
    if (this.eventFlushPromise) return this.eventFlushPromise
    const operation = (async () => {
      for (const [key, event] of this.eventQueue) {
        await this.dependencies.postJson("/ingest/worker-events", event)
        if (this.eventQueue.get(key) === event) this.eventQueue.delete(key)
      }
    })()
    let wrapped!: Promise<void>
    wrapped = operation.finally(() => {
      if (this.eventFlushPromise === wrapped) this.eventFlushPromise = undefined
    })
    this.eventFlushPromise = wrapped
    return wrapped
  }

  private async addProject(project: WikiProject): Promise<ProjectContext> {
    const path = join(project.path, ".llm-wiki", "ingest-queue.json")
    const workerExecutors = createWorkerExecutors(this.dependencies.execute)
    const executors: Partial<Record<TaskKind, TaskExecutor>> = {}
    for (const kind of Object.keys(workerExecutors) as TaskKind[]) {
      executors[kind] = (execution) => workerExecutors[kind](
        execution, projectRuntimeState(this.state, context.project), this.emit,
      )
    }
    const context: ProjectContext = {
      project, inboxCorrupt: false, commands: new Map(),
      core: new TaskQueueCore(project, {
        persist: (snapshot) => this.dependencies.writeSnapshot(path, snapshot),
        handlers: createTaskKindHandlers(project.path),
        executors,
        canExecute: async () => {
          await this.config()
          return !this.stopping && hasUsableLlm(projectRuntimeState(this.state, context.project).llmConfig)
        },
        cleanup: (task, signal) => this.dependencies.cleanup(
          task, projectRuntimeState(this.state, context.project), signal, this.emit,
        ),
        onDrain: (signal) => this.dependencies.sweep(
          projectRuntimeState(this.state, context.project), signal, this.emit,
        ),
        publish: (snapshot) => this.emit({ name: "ingest://queue-updated", payload: {
          ...snapshot, queue: snapshot, workerOnline: true,
        }, revision: snapshot.revision }),
        onError: (error) => { context.error = String(error); this.dependencies.logError(error) },
      }),
    }
    const saved = await this.dependencies.readSnapshot(path)
    if (saved.error || saved.quarantined) throw new Error(saved.error ?? "Queue snapshot quarantined")
    const legacy = await this.dependencies.importLegacyDedup(project.path, saved.value).catch(() => null)
    context.core.restore(legacy ? mergeLegacySnapshot(saved.value, legacy.tasks) : saved.value)
    // Persist the normalized v2 snapshot (held backlog flags, migrated legacy
    // tasks) before marking the legacy file migrated, so a crash cannot lose it.
    if (saved.value != null || legacy) {
      await this.dependencies.writeSnapshot(path, context.core.snapshot())
    }
    if (legacy) await legacy.markMigrated()
    this.projects.set(project.id, context)
    return context
  }

  private async consume(context: ProjectContext): Promise<boolean> {
    if (context.inboxCorrupt) return false
    const base = `/projects/${encodeURIComponent(context.project.id)}/ingest`
    const inbox = await this.dependencies.requestJson<{
      records: Array<InboxCommandRecord & { offset?: number }>
      nextOffset: number; corrupt?: boolean; error?: string; shutdown?: boolean
    }>(`${base}/commands?offset=0`)
    if (inbox.shutdown) { this.stop(); return false }
    if (inbox.corrupt) {
      context.inboxCorrupt = true
      context.error = inbox.error ?? "Ingest inbox corrupt"
      this.emit({ name: "ingest://status", payload: {
        projectId: context.project.id, inboxCorrupt: true, error: context.error,
      } })
      return false
    }
    for (const record of inbox.records) {
      if (context.commands.has(record.commandId)) continue
      const operation = { completion: Promise.resolve(), done: false, error: undefined as unknown }
      // applyCommand starts its ordered mutation immediately. A drain barrier may stay
      // pending while later cancel/resume commands still need to reach the core.
      operation.completion = context.core.applyCommand(record)
        .then(() => { operation.done = true })
        .catch((error) => { operation.error = error })
      context.commands.set(record.commandId, operation)
    }
    const operations = inbox.records.map((record) => context.commands.get(record.commandId)!)
    // Let short durable commands complete without blocking heartbeat/session polling on
    // long-running pause or cancellation barriers.
    await Promise.race([
      Promise.all(operations.map((operation) => operation.completion)),
      new Promise<void>((resolve) => setImmediate(resolve)),
    ])
    const failed = operations.find((operation) => operation.error)
    if (failed) throw failed.error
    // Always read from zero: persisted command receipts resolve an uncertain ack response safely.
    if (inbox.records.length && operations.every((operation) => operation.done)) {
      await this.dependencies.postJson(`${base}/commands/ack`, {
        offset: inbox.nextOffset, commandIds: inbox.records.map((record) => record.commandId),
      })
      for (const record of inbox.records) context.commands.delete(record.commandId)
    }
    await context.core.kick()
    return inbox.records.length > 0
  }

  tick(): Promise<boolean> {
    if (!this.tickPromise) this.tickPromise = this.tickOnce().finally(() => { this.tickPromise = undefined })
    return this.tickPromise
  }

  private async tickOnce(): Promise<boolean> {
    if (this.stopping) return false
    await this.config()
    if (this.stopping) return false
    const { projects } = await this.dependencies.requestJson<{ projects: WikiProject[] }>("/projects")
    const current = new Set(projects.map((project) => project.id))
    for (const [id, context] of this.projects) {
      if (!current.has(id)) { await context.core.shutdown(); this.projects.delete(id) }
    }
    let active = false
    await Promise.all(projects.map(async (project) => {
      try {
        let context = this.projects.get(project.id)
        if (context && context.project.path !== project.path) {
          await context.core.shutdown(); this.projects.delete(project.id); context = undefined
        }
        context ??= await this.addProject(project)
        context.project = project
        const consumed = await this.consume(context)
        const tasks = context.core.snapshot().tasks
        if (consumed || tasks.some((task) => task.status === "pending" || task.status === "processing")) {
          active = true
        }
      } catch (error) {
        if (error instanceof WorkerSessionExpired) throw error
        this.dependencies.logError(error)
        this.emit({ name: "ingest://status", payload: { projectId: project.id, error: String(error) } })
      }
    }))
    if (!this.schedulerRun && !this.stopping) {
      this.schedulerRun = this.scheduler.sweep(projects).catch((error) => {
        if (error instanceof WorkerSessionExpired) { this.fatal = error; this.stop() }
        this.dependencies.logError(error)
      }).finally(() => { this.schedulerRun = undefined })
    }
    if (this.schedulerRun || this.eventQueue.size > 0 || this.eventFlushPromise) active = true
    await this.flushEvents()
    const identity = workerIdentity()
    const heartbeat = await this.dependencies.postJson<{ shutdown?: boolean }>("/ingest/worker/heartbeat", {
      instanceId: identity.instanceId, generation: identity.generation,
      serverInstanceId: identity.serverInstanceId, workerOnline: true,
      projects: [...this.projects.values()].map((context) => ({
        projectId: context.project.id, revision: context.core.snapshot().revision,
        inboxCorrupt: context.inboxCorrupt, error: context.error,
      })),
    })
    if (heartbeat.shutdown) this.stop()
    return active
  }

  private async localCommand(projectId: string, command: IngestCommand, id: string): Promise<void> {
    if (this.stopping) throw new Error("Ingest worker is shutting down")
    const context = this.projects.get(projectId)
    if (!context || context.inboxCorrupt) throw new Error("Project queue is unavailable")
    await context.core.applyCommand({ commandId: id, idempotencyKey: id, command, ts: Date.now() })
    await context.core.kick()
  }

  /**
   * Run one scheduled-import mutating fs call under the project lease so the
   * request carries X-LLM-Wiki-Lease. Sharing the lease with running ingest
   * tasks (same holder/instance/generation) means scans and tasks never
   * conflict with each other, and the server middleware no longer mints an
   * ``http:*`` lease that would collide with the worker's own.
   */
  private async withSchedulerLease<T>(
    project: { id: string; path: string },
    operation: () => Promise<T>,
  ): Promise<T> {
    let lastError: unknown
    for (let attempt = 0; attempt < 3; attempt += 1) {
      if (attempt > 0) await new Promise((resolve) => setTimeout(resolve, 750 * attempt))
      try {
        const lease = await acquireProjectLease(project.id)
        try {
          return await pipelineContext.run({
            state: this.schedulerRuntimeState(project), leaseToken: lease.token,
            signal: lease.signal, emit: this.emit, activities: [], reviews: [],
          }, operation)
        } finally { await lease.release() }
      } catch (error) {
        lastError = error
        if (!isLeaseBusy(error)) throw error
      }
    }
    throw lastError
  }

  private schedulerRuntimeState(project: { id: string; path: string }): WikiState {
    // projectRuntimeState only reads project.id; prefer the full registered
    // project so the runtime state keeps its normal shape.
    const registered = this.projects.get(project.id)?.project
    return projectRuntimeState(this.state, registered ?? project as WikiProject)
  }

  private createScheduler(): ReturnType<typeof createScheduledImportScheduler> {
    const fsQuery = (path: string, extras: Record<string, string> = {}) => {
      const query = new URLSearchParams({ path, ...extras })
      return query.toString()
    }
    const stat = (path: string) => this.dependencies.requestJson<{ size: number; modified: number; md5: string }>(`/fs/stat?${fsQuery(path, { md5: "true" })}`)
    return createScheduledImportScheduler({
      copyFile: (project, source, destination) => this.withSchedulerLease(
        project, () => this.dependencies.postJson("/fs/copy", { source, destination }),
      ),
      fileExists: async (path) => {
        try { await stat(path); return true }
        catch (error) { if (isNotFound(error)) return false; throw error }
      },
      getFileMd5: async (path) => (await stat(path)).md5,
      getFileModifiedTime: async (path) => (await stat(path)).modified,
      getFileSize: async (path) => (await stat(path)).size,
      listDirectory: (path) => this.dependencies.requestJson<FileNode[]>(`/fs/list?${fsQuery(path, { includeHidden: "true" })}`),
      readFile: async (path) => {
        const { request } = await import("./client")
        return (await request(`/fs/text?${fsQuery(path)}`)).text()
      },
      writeFileAtomic: async (project, path, content) => {
        const { request } = await import("./client")
        await this.withSchedulerLease(project, () => request(`/fs/text?${fsQuery(path, { atomic: "true" })}`, {
          method: "POST", body: content, headers: { "Content-Type": "text/plain; charset=utf-8" },
        }))
      },
      loadConfig: async (project) => (await this.dependencies.requestJson<{ config: ScheduledImportConfig }>(
        `/projects/${encodeURIComponent(project.id)}/scheduled-import/config`,
      )).config,
      saveLastScan: (project, lastScan, scannedConfig) => this.dependencies.postJson(
        `/projects/${encodeURIComponent(project.id)}/scheduled-import/config`, {
          lastScan, expectedConfigRevision: (scannedConfig as ScheduledImportConfig & { configRevision?: number }).configRevision,
        }, "PUT",
      ),
      loadSourceWatchConfig: async () => normalizeSourceWatchConfig(this.state.sourceWatchConfig as Partial<SourceWatchConfig>),
      isIngestableSourcePath,
      enqueue: async (project, paths, versions) => {
        const ids: string[] = []
        for (const path of paths) {
          const id = `scheduled:${project.id}:${path}:${versions[path]}`
          await this.localCommand(project.id, {
            type: "enqueue",
            tasks: [{ kind: "ingest", payload: { sourcePath: path, folderContext: "" } }],
          }, id)
          ids.push(id)
        }
        return ids
      },
      discardTasksForSources: async (project, paths) => {
        const context = this.projects.get(project.id)
        if (!context) return
        const relative = paths.map((path) => path.replace(/\\/g, "/").replace(`${project.path.replace(/\\/g, "/")}/`, ""))
        const taskIds = context.core.snapshot().tasks.filter((task) => {
          if (task.kind !== "ingest") return false
          if (
            typeof task.payload !== "object"
            || task.payload === null
            || !("sourcePath" in task.payload)
            || typeof task.payload.sourcePath !== "string"
          ) {
            return false
          }
          return relative.includes(task.payload.sourcePath)
        }).map((task) => task.id)
        await this.localCommand(project.id, { type: "remove", taskIds }, `scheduled-remove:${++this.eventSequence}:${Date.now()}`)
      },
      deleteSourceFile: async (project, path, fileAlreadyDeleted) => {
        const context = this.projects.get(project.id)
        if (!context) throw new Error("Project queue is unavailable")
        const lease = await acquireProjectLease(project.id)
        try {
          await pipelineContext.run({
            state: projectRuntimeState(this.state, context.project), leaseToken: lease.token,
            signal: lease.signal, emit: this.emit, activities: [], reviews: [],
          }, () => withProjectLock(project.path, () => cleanupSource(project.path, path, fileAlreadyDeleted)))
          lease.check()
        } finally { await lease.release() }
      },
      publishStatus: async (project, status) => {
        await this.dependencies.writeSnapshot(join(project.path, ".llm-wiki", "scheduled-import-status.json"), status)
        this.emit({ name: "scheduled-import://status", payload: { projectId: project.id, ...status } })
      },
      publishQueueUpdated: async (project) => {
        const snapshot = this.projects.get(project.id)?.core.snapshot()
        if (snapshot) this.emit({ name: "ingest://queue-updated", revision: snapshot.revision, payload: { ...snapshot, queue: snapshot } })
      },
    })
  }

  stop(): void {
    if (this.stopping) return
    this.stopping = true
    if (this.traceFlushTimer) clearTimeout(this.traceFlushTimer)
    this.traceFlushTimer = undefined
    this.wake?.()
    // Inbox drain barriers and scheduled cleanup can themselves be waiting on active runs.
    // Abort now so a tick waiting for those barriers can reach the final shutdown join.
    for (const context of this.projects.values()) {
      void context.core.shutdown().catch(this.dependencies.logError)
    }
  }

  /**
   * Poll the control plane. Active work keeps the 1s cadence; an idle worker
   * backs off up to MAX_IDLE_POLL_INTERVAL_MS. That cap stays below the
   * server's 15s worker heartbeat TTL, so each tick still heartbeats in time.
   * While idle, a server-side long-poll wakes the loop as soon as any project
   * inbox gains a command, so enqueue confirmation does not wait out the
   * backoff; the backoff poll remains the compensation path if the hint is
   * lost or the request fails.
   */
  async run(intervalMs = 1_000, maxIdleIntervalMs = MAX_IDLE_POLL_INTERVAL_MS): Promise<void> {
    let failures = 0
    let idleDelay = intervalMs
    try {
      while (!this.stopping) {
        let active = false
        try { active = await this.tick(); failures = 0 }
        catch (error) {
          if (error instanceof WorkerSessionExpired) throw error
          this.dependencies.logError(error)
          failures += 1
          if (failures >= 5) throw new Error(`Ingest worker lost its server session: ${String(error)}`)
        }
        if (!this.stopping) {
          let delay: number
          if (active) {
            idleDelay = intervalMs
            delay = intervalMs
          } else {
            delay = idleDelay
            idleDelay = Math.min(Math.max(maxIdleIntervalMs, intervalMs), idleDelay * 2)
          }
          await this.waitForNextTick(delay, !active)
        }
      }
      if (this.fatal) throw this.fatal
    } finally { await this.shutdown() }
  }

  private waitForNextTick(delayMs: number, listenNotify: boolean): Promise<void> {
    let resolve!: () => void
    const promise = new Promise<void>((done) => { resolve = done })
    const finish = () => {
      clearTimeout(timer)
      if (this.wake === wake) this.wake = undefined
      resolve()
    }
    const timer = setTimeout(finish, delayMs)
    const wake = () => { finish() }
    this.wake = wake
    // Idle waits ride the server's command-arrival long-poll; active 1s
    // cadences skip it to avoid piling up abandoned long-poll requests.
    if (listenNotify && !this.stopping) this.listenForInboxCommand(finish)
    return promise
  }

  /** Idle long-poll: resolve the pending tick wait when a command lands. */
  private listenForInboxCommand(finish: () => void): void {
    void (async () => {
      try {
        const { version, woke } = await waitInboxNotification(
          Math.min(MAX_IDLE_POLL_INTERVAL_MS - 1_000, 8_000), this.inboxNotifyVersion,
        )
        if (this.stopping) return
        if (version > this.inboxNotifyVersion) this.inboxNotifyVersion = version
        if (woke) finish()
      } catch {
        // Notification is best-effort; the backoff timer still fires.
      }
    })()
  }

  async shutdown(): Promise<void> {
    this.stop()
    await this.tickPromise?.catch(this.dependencies.logError)
    const drained = await Promise.allSettled([
      ...[...this.projects.values()].map((context) => context.core.shutdown()),
      this.schedulerRun ?? Promise.resolve(),
    ])
    try {
      while (this.eventQueue.size || this.eventFlushPromise) await this.flushEvents()
    } catch (error) { this.dependencies.logError(error) }
    const failed = drained.find((result) => result.status === "rejected")
    if (failed?.status === "rejected") throw failed.reason
  }
}
