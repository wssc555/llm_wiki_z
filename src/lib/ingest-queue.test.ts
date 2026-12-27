import { afterEach, beforeEach, describe, expect, it, vi } from "vitest"
import {
  TaskQueueCore, createTaskKindHandlers, MAX_TRANSIENT_RETRIES, TRANSIENT_RETRY_MS,
  type QueueSnapshot, type QueueTask, type TaskExecution, type TaskExecutor, type TaskQueueDependencies,
} from "./task-queue-core"
import type { IngestTaskExecution } from "./ingest-worker/pipeline"
import type { InboxCommandRecord, IngestCommand, QueueTaskInput } from "./ingest-worker/protocol"

// Migrated from the browser-owned queue. State-machine contracts run against the
// same core used by the worker. HTTP receipts, SSE/polling, offline enqueue and
// project-view detachment remain in ingest-queue-browser.test.ts. The facade
// cases below retain public selection/counting and explicit cleanup contracts.
const browser = vi.hoisted(() => ({
  tasks: [] as IngestTask[],
  projectId: "project-a" as string | null,
  send: vi.fn(async () => ({ commandId: "receipt" })),
  refresh: vi.fn(async () => {}),
  wait: vi.fn(async () => ({ tasks: browser.tasks })),
  cascade: vi.fn(async (_project: string, _path: string) => {}),
}))
vi.mock("./ingest-queue-commands", () => ({
  sendIngestCommand: browser.send,
  fetchIngestResource: vi.fn(async () => ({ status: { workerOnline: true } })),
}))
vi.mock("./ingest-queue-view", () => ({
  IngestCommandPendingError: class IngestCommandPendingError extends Error {
    commandId = ""
    pendingTasks: IngestTask[] = []
  },
  getQueueSnapshot: () => ({ tasks: browser.tasks, workerLimit: 1, paused: false, userPaused: false }),
  getViewedProjectId: () => browser.projectId,
  getIngestWorkerStatus: () => ({ workerOnline: true }),
  readQueueSnapshot: async () => ({ tasks: browser.tasks }),
  refreshQueueView: browser.refresh,
  waitForIngestCommand: browser.wait,
  subscribeQueueSnapshot: vi.fn(),
  attachQueueView: vi.fn(),
  clearQueueView: vi.fn(),
}))
vi.mock("./wiki-page-delete", () => ({ cascadeDeleteWikiPage: browser.cascade }))

import * as facade from "./ingest-queue"
import type { IngestTask } from "./ingest-queue"
import { isRestartableRow } from "./task-dock-rows"

let commandId = 0
const cores: TaskQueueCore[] = []
const releaseGates: Array<() => void> = []

function record(command: IngestCommand): InboxCommandRecord {
  const id = `regression-${++commandId}`
  return { commandId: id, idempotencyKey: id, ts: Date.now(), command }
}

function task(id: string, status: IngestTask["status"] = "pending", extra: Partial<IngestTask> = {}): IngestTask {
  const sourcePath = extra.sourcePath ?? `${id}.md`
  const folderContext = extra.folderContext ?? ""
  const { sourcePath: _sourcePath, folderContext: _folderContext, ...rest } = extra
  return {
    id, projectId: "project-a", kind: "ingest",
    payload: { sourcePath, folderContext },
    sourcePath, folderContext, status, addedAt: 1, error: null, retryCount: 0,
    ...(extra.writtenFiles !== undefined ? { result: extra.writtenFiles } : {}),
    ...rest,
  }
}

function sourceOf(task: QueueTask): string {
  if (
    task.kind !== "ingest"
    || typeof task.payload !== "object"
    || task.payload === null
    || Array.isArray(task.payload)
    || !("sourcePath" in task.payload)
    || typeof task.payload.sourcePath !== "string"
  ) {
    throw new Error("Task has no ingest sourcePath")
  }
  return task.payload.sourcePath
}

function gate() {
  let resolve!: (files: string[]) => void
  let reject!: (error: Error) => void
  const promise = new Promise<string[]>((done, fail) => { resolve = done; reject = fail })
  releaseGates.push(() => resolve(["wiki/released.md"]))
  return { promise, resolve, reject }
}

function harness(
  options: Partial<TaskQueueDependencies> & { execute?: (execution: IngestTaskExecution) => Promise<string[]> } = {},
  projectId = "project-a",
) {
  const saved: QueueSnapshot[] = []
  const execute = vi.fn(options.execute ?? (async () => ["wiki/source.md"]))
  const persist = vi.fn(options.persist ?? (async (snapshot) => { saved.push(structuredClone(snapshot)) }))
  const cleanup = vi.fn(options.cleanup ?? (async () => {}))
  const onDrain = vi.fn(options.onDrain ?? (async () => {}))
  const onError = vi.fn(options.onError ?? (() => {}))
  const ingestExecutor: TaskExecutor = async (execution: TaskExecution) => {
    const ingest: IngestTaskExecution = {
      task: execution.task,
      signal: execution.signal,
      onResult: execution.onResult,
      onFileWritten: (path) => { written.add(path) },
      onCleanupComplete: execution.onCleanupComplete ?? (async () => {}),
      runCommit: execution.runCommit ?? ((operation) => operation()),
    }
    const files = await execute(ingest)
    if (!files.length) throw new Error("Ingest produced no output files")
    return [...new Set([...files, ...written])]
  }
  const written = new Set<string>()
  const { execute: _ignoredExecute, ...restOptions } = options
  const core = new TaskQueueCore({ id: projectId, path: process.cwd() }, {
    ...restOptions,
    handlers: createTaskKindHandlers(process.cwd()),
    executors: { ingest: ingestExecutor },
    persist, cleanup, onDrain, onError,
    canExecute: options.canExecute ?? (async () => true), random: options.random ?? (() => 0.5),
  })
  cores.push(core)
  return { core, saved, execute, persist, cleanup, onDrain, onError }
}

async function enqueue(core: TaskQueueCore, ...sources: string[]) {
  const tasks: QueueTaskInput[] = sources.map((sourcePath) => ({
    id: sourcePath, kind: "ingest", payload: { sourcePath, folderContext: "folder context" },
  }))
  await core.applyCommand(record({ type: "enqueue", tasks }))
}

async function flush() { await vi.advanceTimersByTimeAsync(0) }
async function start(core: TaskQueueCore) { await core.kick(); await flush() }

beforeEach(() => {
  vi.useFakeTimers()
  browser.tasks = []
  browser.projectId = "project-a"
  vi.clearAllMocks()
  browser.send.mockResolvedValue({ commandId: "receipt" })
  browser.cascade.mockResolvedValue(undefined)
})

afterEach(async () => {
  releaseGates.splice(0).forEach((release) => release())
  await Promise.all(cores.splice(0).map((core) => core.shutdown().catch(() => {})))
  vi.useRealTimers()
})

describe("ingest queue migrated enqueue and worker contracts", () => {
  it("persists enqueue before dispatch, including context, project and stable task ID", async () => {
    const h = harness()
    await enqueue(h.core, "raw/sources/论文.md")
    expect(h.execute).not.toHaveBeenCalled()
    expect(h.saved[0].tasks[0]).toMatchObject({ id: "raw/sources/论文.md", projectId: "project-a", kind: "ingest", payload: { sourcePath: "raw/sources/论文.md", folderContext: "folder context" }, status: "pending" })
    await start(h.core)
    expect(h.execute.mock.calls[0][0].task).toMatchObject({ kind: "ingest", payload: { sourcePath: "raw/sources/论文.md", folderContext: "folder context" } })
    expect(h.core.snapshot().tasks[0].status).toBe("done")
  })

  it.each([[0, 1], [-1, 1], [2.9, 2], [99, 8], [NaN, 1], [Infinity, 1]])("clamps worker limit %s to %s", async (n, expected) => {
    const { core } = harness()
    await core.applyCommand(record({ type: "setLimit", n }))
    expect(core.snapshot().workerLimit).toBe(expected)
  })

  it("deduplicates pending sources and normalizes Windows separators", async () => {
    const { core } = harness()
    await enqueue(core, "raw\\sources\\a.md", "raw/sources/a.md")
    expect(core.snapshot().tasks).toHaveLength(1)
    expect(sourceOf(core.snapshot().tasks[0])).toBe("raw/sources/a.md")
  })

  it("runs a batch serially and keeps same-timestamp completed rows in their slots", async () => {
    const first = gate()
    const second = gate()
    const h = harness({ execute: ({ task }) => sourceOf(task) === "a.md" ? first.promise : second.promise })
    await enqueue(h.core, "a.md", "b.md")
    await start(h.core)
    expect(h.execute).toHaveBeenCalledTimes(1)
    first.resolve(["wiki/a.md"])
    await flush()
    expect(h.execute).toHaveBeenCalledTimes(2)
    expect(h.core.snapshot().tasks.map(({ status, addedAt }) => [status, addedAt])).toEqual([["done", Date.now()], ["processing", Date.now()]])
    expect(h.saved[h.saved.length - 1].tasks.map(({ id }) => id)).toEqual(["b.md"])
  })

  it("fills the worker pool and replaces only the worker that exits", async () => {
    const gates = [gate(), gate(), gate()]
    let next = 0
    const h = harness({ execute: () => gates[next++].promise })
    await h.core.applyCommand(record({ type: "setLimit", n: 2 }))
    await enqueue(h.core, "a.md", "b.md", "c.md")
    await start(h.core)
    expect(h.execute).toHaveBeenCalledTimes(2)
    gates[0].resolve(["wiki/a.md"])
    await flush()
    expect(h.execute).toHaveBeenCalledTimes(3)
    expect(h.core.snapshot().tasks.map(({ status }) => status)).toEqual(["done", "processing", "processing"])
  })

  it("retains one pending rerun while a restored source is already processing", async () => {
    const running = gate()
    const h = harness({ execute: () => running.promise })
    h.core.restore([task("restored", "processing", { sourcePath: "raw/sources/a.md" })])
    await start(h.core)
    await enqueue(h.core, "raw/sources/a.md", "raw/sources/a.md")
    await start(h.core)
    expect(h.core.snapshot().tasks.map(({ status }) => status)).toEqual(["processing", "pending"])
    expect(h.execute).toHaveBeenCalledTimes(1)
    running.resolve(["wiki/a.md"])
    await flush()
    expect(h.execute).toHaveBeenCalledTimes(2)
  })

  it("records returned and streamed files once with a completion timestamp", async () => {
    const h = harness({ execute: async ({ onFileWritten }) => {
      onFileWritten("wiki/a.md")
      onFileWritten("wiki/merged.md")
      return ["wiki/a.md"]
    } })
    await enqueue(h.core, "a.md")
    await start(h.core)
    expect(h.core.snapshot().tasks[0]).toMatchObject({ status: "done", error: null, completedAt: Date.now(), result: ["wiki/a.md", "wiki/merged.md"] })
    const snapshot = h.core.snapshot()
    snapshot.tasks[0].status = "failed"
    expect(h.core.snapshot().tasks[0].status).toBe("done")
  })

  it("forgets completed rows when a fresh idle batch begins", async () => {
    const h = harness()
    await enqueue(h.core, "old.md")
    await start(h.core)
    await enqueue(h.core, "new.md")
    expect(h.core.snapshot().tasks.map(({ id }) => id)).toEqual(["new.md"])
  })

  it("contains publisher exceptions after persistence and continues processing", async () => {
    const h = harness({ publish: () => { throw new Error("subscriber failed") } })
    await enqueue(h.core, "a.md")
    await start(h.core)
    expect(h.saved[0].tasks[0].status).toBe("pending")
    expect(h.core.snapshot().tasks[0].status).toBe("done")
    expect(h.onError).toHaveBeenCalledWith(expect.objectContaining({ message: "subscriber failed" }))
  })
})

describe("ingest queue migrated retry contracts", () => {
  it("holds later work until the first task exhausts all three retries", async () => {
    const h = harness({ execute: async () => { throw new Error("temporary") } })
    await enqueue(h.core, "a.md", "b.md")
    await start(h.core)
    expect(h.execute).toHaveBeenCalledTimes(1)
    for (const delay of [3_000, 6_000, 12_000, 3_000, 6_000, 12_000]) await vi.advanceTimersByTimeAsync(delay)
    expect(h.execute.mock.calls.map(([execution]) => sourceOf(execution.task))).toEqual([...Array(4).fill("a.md"), ...Array(4).fill("b.md")])
    expect(h.core.snapshot().tasks.every((task) => task.status === "failed" && task.retryCount === 3 && task.retryAt === undefined)).toBe(true)
  })

  it("holds later work until a transient retry succeeds", async () => {
    const h = harness()
    h.execute.mockRejectedValueOnce(new Error("transient"))
    await enqueue(h.core, "flaky.md", "next.md")
    await start(h.core)
    await vi.advanceTimersByTimeAsync(2_999)
    expect(h.execute).toHaveBeenCalledTimes(1)
    await vi.advanceTimersByTimeAsync(1)
    expect(h.execute.mock.calls.map(([execution]) => sourceOf(execution.task))).toEqual(["flaky.md", "flaky.md", "next.md"])
    expect(h.core.snapshot().tasks.every(({ status }) => status === "done")).toBe(true)
  })

  it("requeues lease-busy failures on a short delay without consuming the retry budget", async () => {
    const h = harness()
    h.execute.mockRejectedValueOnce(
      Object.assign(new Error("project is locked by another writer"), { transient: true }),
    )
    await enqueue(h.core, "locked.md")
    await start(h.core)
    expect(h.core.snapshot().tasks[0]).toMatchObject({
      status: "pending", retryCount: 0, transientFails: 1,
      error: "project is locked by another writer",
    })
    await vi.advanceTimersByTimeAsync(TRANSIENT_RETRY_MS - 1)
    expect(h.execute).toHaveBeenCalledTimes(1)
    await vi.advanceTimersByTimeAsync(1)
    expect(h.execute).toHaveBeenCalledTimes(2)
    expect(h.core.snapshot().tasks[0].status).toBe("done")
  })

  it("marks a task failed only after the transient lease-busy streak caps out", async () => {
    const h = harness({
      execute: async () => {
        throw Object.assign(new Error("project is locked by another writer"), { transient: true })
      },
    })
    await enqueue(h.core, "locked.md")
    await start(h.core)
    expect(h.execute).toHaveBeenCalledTimes(1)
    for (let attempt = 0; attempt < MAX_TRANSIENT_RETRIES; attempt += 1) {
      await vi.advanceTimersByTimeAsync(TRANSIENT_RETRY_MS)
    }
    expect(h.execute).toHaveBeenCalledTimes(MAX_TRANSIENT_RETRIES + 1)
    expect(h.core.snapshot().tasks[0]).toMatchObject({ status: "failed", retryCount: 0 })
  })

  it("resets the transient streak after a real failure consumes the retry budget", async () => {
    const h = harness({
      execute: async ({ task }) => {
        if (task.retryCount === 0 && (task.transientFails ?? 0) === 0) {
          throw Object.assign(new Error("project is locked by another writer"), { transient: true })
        }
        throw new Error("hard failure")
      },
    })
    await enqueue(h.core, "mixed.md")
    await start(h.core)
    expect(h.core.snapshot().tasks[0]).toMatchObject({ status: "pending", transientFails: 1, retryCount: 0 })
    await vi.advanceTimersByTimeAsync(TRANSIENT_RETRY_MS)
    const mixed = h.core.snapshot().tasks[0]
    expect(mixed).toMatchObject({ status: "pending", retryCount: 1 })
    expect(mixed.transientFails).toBeUndefined()
    for (const delay of [3_000, 6_000, 12_000]) await vi.advanceTimersByTimeAsync(delay)
    expect(h.core.snapshot().tasks[0]).toMatchObject({ status: "failed", retryCount: 3 })
  })

  it("backs off a quota error without aborting or pausing a running sibling", async () => {
    const limited = gate()
    const sibling = gate()
    const h = harness()
    h.execute.mockImplementationOnce(() => limited.promise).mockImplementationOnce(() => sibling.promise)
    await h.core.applyCommand(record({ type: "setLimit", n: 2 }))
    await enqueue(h.core, "limited.md", "sibling.md", "later.md")
    await start(h.core)
    limited.reject(new Error("429 usage limit exceeded"))
    await flush()
    const signal = h.execute.mock.calls[1][0].signal
    expect(signal.aborted).toBe(false)
    expect(h.core.snapshot()).toMatchObject({ paused: false, tasks: [{ status: "pending", retryCount: 1, retryAt: Date.now() + 3_000, error: "429 usage limit exceeded" }, { status: "processing" }, { status: "pending" }] })
    expect(h.execute).toHaveBeenCalledTimes(2)
  })

  it("treats empty output as failure and eventually exhausts retries", async () => {
    const h = harness({ execute: async () => [] })
    await enqueue(h.core, "empty.md")
    await start(h.core)
    expect(h.core.snapshot().tasks[0]).toMatchObject({ status: "pending", retryCount: 1, error: "Ingest produced no output files" })
    for (const delay of [3_000, 6_000, 12_000]) await vi.advanceTimersByTimeAsync(delay)
    expect(h.execute).toHaveBeenCalledTimes(4)
    expect(h.core.snapshot().tasks[0].status).toBe("failed")
    expect(h.onDrain).not.toHaveBeenCalled()
  })

  it("resets selected stopped rows in queue order and ignores active, pending and unknown rows", async () => {
    const running = gate()
    const h = harness({ execute: () => running.promise })
    h.core.restore([task("a", "failed", { retryCount: 3, retryAt: Date.now() + 50_000, error: "bad", completedAt: 2, writtenFiles: ["old"] }), task("b", "cancelled"), task("c")])
    await h.core.applyCommand(record({ type: "retry", taskIds: ["b", "a", "c", "missing"] }))
    expect(h.core.snapshot().tasks.map(({ id, status, retryCount, error, retryAt, completedAt, result }) => ({ id, status, retryCount, error, retryAt, completedAt, result }))).toEqual(["a", "b", "c"].map((id) => ({ id, status: "pending", retryCount: 0, error: null, retryAt: undefined, completedAt: undefined, result: undefined })))
    await start(h.core)
    await h.core.applyCommand(record({ type: "retry", taskIds: ["a"] }))
    await start(h.core)
    expect(h.execute).toHaveBeenCalledTimes(1)
  })

  it("retryAllFailed preserves explicit user pause, then resume runs every failed row", async () => {
    const h = harness()
    h.core.restore({ tasks: [task("a", "failed"), task("b", "cancelled"), task("c", "failed")], userPaused: true })
    await h.core.applyCommand(record({ type: "retryAllFailed" }))
    await start(h.core)
    expect(h.core.snapshot()).toMatchObject({ userPaused: true, tasks: [{ status: "pending" }, { status: "cancelled" }, { status: "pending" }] })
    expect(h.execute).not.toHaveBeenCalled()
    await h.core.applyCommand(record({ type: "resume" }))
    await start(h.core)
    expect(h.execute.mock.calls.map(([execution]) => execution.task.id)).toEqual(["a", "c"])
  })

  it("retry clears a pending LLM banner without resetting its retry budget", async () => {
    const banner = "LLM not configured — set an ingest model in Settings, then resume"
    const retryAt = Date.now() + 60_000
    const h = harness()
    h.core.restore([
      task("banner", "pending", { error: banner, retryCount: 2, retryAt }),
      task("plain", "pending", { error: "network timeout", retryCount: 1 }),
    ])
    await h.core.applyCommand(record({ type: "retry", taskIds: ["banner", "plain"] }))
    expect(h.core.snapshot().tasks).toMatchObject([
      { id: "banner", status: "pending", error: null, retryCount: 2, retryAt },
      { id: "plain", status: "pending", error: "network timeout", retryCount: 1 },
    ])
  })

  it("schedule clears leftover LLM banners once ready while keeping backoff, order and a single save", async () => {
    const banner = "LLM not configured — set an ingest model in Settings, then resume"
    const running = gate()
    const canExecute = vi.fn(async () => true)
    const h = harness({ execute: () => running.promise, canExecute })
    // `first` is dispatched (limit 1); the other two keep their slot and budget.
    h.core.restore({ blockedOnLlmConfig: true, tasks: [
      task("first", "pending", { error: banner, retryCount: 1, addedAt: 11 }),
      task("second", "pending", { error: banner, retryCount: 2, addedAt: 22 }),
      task("third", "pending", { error: banner, retryCount: 3, addedAt: 33 }),
    ] })
    await start(h.core)
    expect(h.core.snapshot()).toMatchObject({
      blockedOnLlmConfig: false,
      tasks: [
        { id: "first", status: "processing", error: null, retryCount: 1, addedAt: 11 },
        { id: "second", status: "pending", error: null, retryCount: 2, addedAt: 22 },
        { id: "third", status: "pending", error: null, retryCount: 3, addedAt: 33 },
      ],
    })
    expect(canExecute).toHaveBeenCalledTimes(1)
    // Unblocked flip, banner sweep and the dispatch share one persist.
    expect(h.persist).toHaveBeenCalledTimes(1)
    expect(h.saved[0].tasks.map(({ id, status }) => [id, status])).toEqual([["first", "processing"], ["second", "pending"], ["third", "pending"]])
    expect(h.saved[0]).toMatchObject({ blockedOnLlmConfig: false })
  })

  it("schedule sweeps banners on rows that are still backing off", async () => {
    const banner = "LLM not configured — set an ingest model in Settings, then resume"
    const retryAt = Date.now() + 60_000
    const h = harness({ canExecute: vi.fn(async () => true) })
    h.core.restore({ blockedOnLlmConfig: true, tasks: [
      task("backoff", "pending", { error: banner, retryCount: 2, retryAt, addedAt: 5 }),
      task("later", "pending", { error: banner, retryCount: 0, addedAt: 6 }),
    ] })
    await start(h.core)
    // No row is dispatched while one is backing off, but both banners go.
    expect(h.execute).not.toHaveBeenCalled()
    expect(h.core.snapshot()).toMatchObject({
      blockedOnLlmConfig: false,
      tasks: [
        { id: "backoff", status: "pending", error: null, retryCount: 2, retryAt, addedAt: 5 },
        { id: "later", status: "pending", error: null, retryCount: 0, addedAt: 6 },
      ],
    })
    expect(h.persist).toHaveBeenCalledTimes(1)
  })

  it("schedule leaves pending LLM banners untouched while configuration is blocked", async () => {
    const banner = "LLM not configured — set an ingest model in Settings, then resume"
    const h = harness({ canExecute: async () => false })
    h.core.restore([task("banner", "pending", { error: banner, retryCount: 1 })])
    await start(h.core)
    expect(h.core.snapshot().tasks[0]).toMatchObject({ status: "pending", error: banner, retryCount: 1 })
    expect(h.core.snapshot().blockedOnLlmConfig).toBe(true)
    expect(h.execute).not.toHaveBeenCalled()
  })

  it("schedule keeps banners on backing-off rows while configuration is blocked", async () => {
    const banner = "LLM not configured — set an ingest model in Settings, then resume"
    const h = harness({ canExecute: async () => false })
    h.core.restore([task("backoff", "pending", { error: banner, retryAt: Date.now() + 60_000 })])
    await start(h.core)
    expect(h.core.snapshot()).toMatchObject({
      blockedOnLlmConfig: true,
      tasks: [{ status: "pending", error: banner }],
    })
  })

  it("re-applying a banner-clearing retry is a no-op", async () => {
    const banner = "LLM not configured — set an ingest model in Settings, then resume"
    const retryAt = Date.now() + 60_000
    const h = harness()
    h.core.restore([task("banner", "pending", { error: banner, retryCount: 2, retryAt, addedAt: 7 })])
    const retry = record({ type: "retry", taskIds: ["banner"] })
    await h.core.applyCommand(retry)
    await h.core.applyCommand(retry)
    await h.core.applyCommand(record({ type: "retry", taskIds: ["banner"] }))
    expect(h.core.snapshot().tasks).toEqual([
      { id: "banner", projectId: "project-a", kind: "ingest", payload: { sourcePath: "banner.md", folderContext: "" }, status: "pending", addedAt: 7, error: null, retryCount: 2, retryAt },
    ])
  })

  it.each([false, true])("honors restored retryAt with expired=%s", async (expired) => {
    const h = harness()
    h.core.restore([task("retry", "pending", { retryCount: 1, retryAt: Date.now() + (expired ? -1 : 3_000) }), task("later")])
    await start(h.core)
    expect(h.execute).toHaveBeenCalledTimes(expired ? 2 : 0)
    if (!expired) {
      await vi.advanceTimersByTimeAsync(2_999)
      expect(h.execute).not.toHaveBeenCalled()
      await vi.advanceTimersByTimeAsync(1)
      expect(h.execute).toHaveBeenCalledTimes(2)
    }
  })

  it("clears the retry timer on worker shutdown", async () => {
    const h = harness({ execute: async () => { throw new Error("temporary") } })
    await enqueue(h.core, "a.md")
    await start(h.core)
    await h.core.shutdown()
    await vi.advanceTimersByTimeAsync(30_000)
    expect(h.execute).toHaveBeenCalledTimes(1)
  })
})

describe("ingest queue migrated rerun cleanup contracts", () => {
  it("cleans a completed source before replacing its row at the tail", async () => {
    const running = gate()
    const h = harness()
    h.execute.mockResolvedValueOnce(["wiki/a.md"]).mockImplementation(() => running.promise)
    await enqueue(h.core, "a.md", "b.md")
    await start(h.core)
    await h.core.applyCommand(record({ type: "reingest", taskId: "a.md" }))
    expect(h.cleanup).toHaveBeenCalledWith(expect.objectContaining({ id: "a.md", kind: "ingest", payload: { sourcePath: "a.md", folderContext: "folder context" }, status: "done" }), expect.any(AbortSignal))
    expect(h.core.snapshot().tasks.map((task) => [sourceOf(task), task.status])).toEqual([["b.md", "processing"], ["a.md", "pending"]])
    expect(h.core.snapshot().tasks[1].id).not.toBe("a.md")
  })

  it("keeps the completed row and withholds the receipt when derived-data cleanup fails", async () => {
    const h = harness({ cleanup: async () => { throw new Error("lancedb down") } })
    await enqueue(h.core, "a.md")
    await start(h.core)
    const before = h.core.snapshot()
    const rerun = record({ type: "reingest", taskId: "a.md" })
    await expect(h.core.applyCommand(rerun)).rejects.toThrow("lancedb down")
    expect(h.core.snapshot()).toEqual(before)
    expect(h.core.snapshot().appliedCommandIds).not.toContain(rerun.commandId)
    expect(h.execute).toHaveBeenCalledTimes(1)
    await h.core.applyCommand(record({ type: "clearCompleted" }))
    expect(h.core.snapshot().tasks).toEqual([])
  })

  it.each(["failed", "cancelled"] as const)("reruns a %s row in place without deleting derived data", async (status) => {
    const h = harness()
    h.core.restore([task("stopped", status, { error: "old", retryCount: 3, retryAt: Date.now() + 50_000 })])
    await h.core.applyCommand(record({ type: "reingest", taskId: "stopped" }))
    expect(h.core.snapshot().tasks[0]).toMatchObject({ id: "stopped", status: "pending", error: null, retryCount: 0 })
    expect(h.core.snapshot().tasks[0].retryAt).toBeUndefined()
    expect(h.cleanup).not.toHaveBeenCalled()
  })

  it("ignores rerun requests for pending, processing and missing rows", async () => {
    const running = gate()
    const h = harness({ execute: () => running.promise })
    await enqueue(h.core, "a.md", "b.md")
    await start(h.core)
    for (const taskId of ["a.md", "b.md", "missing"]) await h.core.applyCommand(record({ type: "reingest", taskId }))
    expect(h.core.snapshot().tasks).toHaveLength(2)
    expect(h.cleanup).not.toHaveBeenCalled()
  })

  it("reuses an existing pending rerun and removes the stale completed row", async () => {
    const first = gate()
    const sibling = gate()
    const h = harness({ execute: ({ task }) => sourceOf(task) === "a.md" ? first.promise : sibling.promise })
    await h.core.applyCommand(record({ type: "setLimit", n: 2 }))
    await enqueue(h.core, "a.md", "b.md")
    await start(h.core)
    await enqueue(h.core, "a.md")
    const pendingId = h.core.snapshot().tasks[2].id
    await h.core.applyCommand(record({ type: "setLimit", n: 1 }))
    first.resolve(["wiki/a.md"])
    await flush()
    await h.core.applyCommand(record({ type: "reingest", taskId: "a.md" }))
    expect(h.core.snapshot().tasks.filter((task) => sourceOf(task) === "a.md").map(({ id }) => id)).toEqual([pendingId])
    expect(h.cleanup).toHaveBeenCalledTimes(1)
  })
})

describe("ingest queue migrated cancellation, pause and restore contracts", () => {
  it("cancels only runnable rows and preserves failures and completion metadata", async () => {
    const h = harness()
    h.core.restore([task("pending"), task("failed", "failed", { error: "keep" }), task("cancelled", "cancelled")])
    await h.core.applyCommand(record({ type: "cancelAll" }))
    expect(h.core.snapshot().tasks.map(({ status }) => status)).toEqual(["cancelled", "failed", "cancelled"])
    expect(h.core.snapshot().tasks[1].error).toBe("keep")
    await h.core.applyCommand(record({ type: "cancelAll" }))
    expect(h.execute).not.toHaveBeenCalled()
  })

  it("cancels one active worker without aborting its sibling or deleting merged pages", async () => {
    const first = gate()
    const sibling = gate()
    const h = harness()
    h.execute.mockImplementationOnce(() => first.promise).mockImplementationOnce(() => sibling.promise)
    await h.core.applyCommand(record({ type: "setLimit", n: 2 }))
    await enqueue(h.core, "a.md", "b.md")
    await start(h.core)
    const cancellation = h.core.applyCommand(record({ type: "cancel", taskIds: ["a.md"] }))
    await flush()
    expect(h.execute.mock.calls[0][0].signal.aborted).toBe(true)
    expect(h.execute.mock.calls[1][0].signal.aborted).toBe(false)
    first.resolve(["wiki/pre-existing-merge.md"])
    await cancellation
    expect(h.core.snapshot().tasks[0].status).toBe("cancelled")
    expect(h.cleanup).not.toHaveBeenCalled()
    expect(browser.cascade).not.toHaveBeenCalled()
  })

  it("holds a paused receipt until the aborted run exits, then resumes without a duplicate runner", async () => {
    const first = gate()
    const h = harness()
    h.execute.mockImplementationOnce(() => first.promise)
    await enqueue(h.core, "a.md", "b.md")
    await start(h.core)
    const pause = record({ type: "pause" })
    const pausing = h.core.applyCommand(pause)
    await flush()
    expect(h.execute.mock.calls[0][0].signal.aborted).toBe(true)
    expect(h.core.snapshot()).toMatchObject({ userPaused: true, tasks: [{ status: "pending", retryCount: 0, error: null }, { status: "pending" }] })
    expect(h.core.snapshot().appliedCommandIds).not.toContain(pause.commandId)
    await h.core.applyCommand(record({ type: "resume" }))
    await start(h.core)
    expect(h.execute).toHaveBeenCalledTimes(1)
    first.resolve(["wiki/stale.md"])
    await pausing
    await flush()
    expect(h.execute.mock.calls.map(([execution]) => sourceOf(execution.task))).toEqual(["a.md", "a.md", "b.md"])
    expect(h.core.snapshot().tasks[0].result).toEqual(["wiki/source.md"])
  })

  it("clears user pause after its last queued task is cancelled", async () => {
    const h = harness()
    await enqueue(h.core, "a.md")
    await h.core.applyCommand(record({ type: "pause" }))
    await h.core.applyCommand(record({ type: "cancel", taskIds: ["a.md"] }))
    expect(h.core.snapshot().userPaused).toBe(false)
    await enqueue(h.core, "fresh.md")
    await start(h.core)
    expect(h.core.snapshot().tasks.map(({ status }) => status)).toEqual(["cancelled", "done"])
  })

  it("removes stopped rows durably without losing unselected survivors", async () => {
    const h = harness()
    h.core.restore([task("a", "failed"), task("b", "failed"), task("c", "cancelled")])
    await h.core.applyCommand(record({ type: "remove", taskIds: ["a", "c", "missing"] }))
    expect(h.saved[h.saved.length - 1].tasks.map(({ id }) => id)).toEqual(["b"])
  })

  it("removes a deleted source only after its aborted writes have drained", async () => {
    const running = gate()
    const h = harness({ execute: () => running.promise })
    await enqueue(h.core, "deleted.md", "kept.md")
    await start(h.core)
    const removal = record({ type: "remove", taskIds: ["deleted.md"] })
    const removing = h.core.applyCommand(removal)
    await flush()
    expect(h.core.snapshot().appliedCommandIds).not.toContain(removal.commandId)
    running.resolve(["wiki/stale.md"])
    await removing
    expect(h.core.snapshot().tasks.map((task) => sourceOf(task))).toEqual(["kept.md"])
  })

  it("swaps pending priorities while preserving processing and completed slots", async () => {
    const a = gate()
    const b = gate()
    const h = harness({ execute: ({ task }) => sourceOf(task) === "a.md" ? a.promise : b.promise })
    await h.core.applyCommand(record({ type: "setLimit", n: 2 }))
    await enqueue(h.core, "a.md", "b.md", "c.md", "d.md")
    await start(h.core)
    await h.core.applyCommand(record({ type: "setLimit", n: 1 }))
    b.resolve(["wiki/b.md"])
    await flush()
    await h.core.applyCommand(record({ type: "move", taskId: "d.md", toIndex: 2 }))
    expect(h.core.snapshot().tasks.map(({ id }) => id)).toEqual(["a.md", "b.md", "d.md", "c.md"])
    await h.core.applyCommand(record({ type: "move", taskId: "c.md", toIndex: 0 }))
    expect(h.core.snapshot().tasks[0].id).toBe("a.md")
  })

  it("clearCompleted clears failed and cancelled rows while preserving queued work", async () => {
    const h = harness()
    h.core.restore([task("failed", "failed"), task("cancelled", "cancelled"), task("pending")])
    await h.core.applyCommand(record({ type: "clearCompleted" }))
    expect(h.core.snapshot().tasks.map(({ id }) => id)).toEqual(["pending"])
    expect(h.saved[h.saved.length - 1].tasks.map(({ id }) => id)).toEqual(["pending"])
  })

  it("backfills legacy task defaults and leaves stopped rows stopped on restore", async () => {
    const h = harness()
    h.core.restore([{ id: "old", sourcePath: "raw\\sources\\a.md", status: "processing" }, task("failed", "failed"), task("cancelled", "cancelled"), task("foreign", "pending", { projectId: "other" })])
    expect(h.core.snapshot().tasks).toMatchObject([{ id: "old", projectId: "project-a", kind: "ingest", payload: { sourcePath: "raw/sources/a.md", folderContext: "" }, retryCount: 0, status: "pending" }, { status: "failed" }, { status: "cancelled" }])
  })

  it("blocks restored backlog on missing configuration, then runs it before new work", async () => {
    let ready = false
    const h = harness({ canExecute: async () => ready })
    h.core.restore([task("old")])
    await start(h.core)
    expect(h.core.snapshot()).toMatchObject({ blockedOnLlmConfig: true, userPaused: false })
    await enqueue(h.core, "live.md")
    ready = true
    await h.core.applyCommand(record({ type: "reloadConfig", configRevision: 2 }))
    await start(h.core)
    expect(h.execute.mock.calls.map(([execution]) => sourceOf(execution.task))).toEqual(["old.md", "live.md"])
  })
})

describe("ingest queue migrated successful-drain review sweep contracts", () => {
  it("sweeps once per successfully drained batch and ignores later no-op commands", async () => {
    const h = harness()
    await enqueue(h.core, "a.md", "b.md")
    await start(h.core)
    expect(h.onDrain).toHaveBeenCalledTimes(1)
    expect(h.onDrain).toHaveBeenCalledWith(expect.any(AbortSignal))
    await h.core.applyCommand(record({ type: "cancel", taskIds: ["unknown"] }))
    await start(h.core)
    expect(h.onDrain).toHaveBeenCalledTimes(1)
    await enqueue(h.core, "c.md")
    await start(h.core)
    expect(h.onDrain).toHaveBeenCalledTimes(2)
  })

  it("does not sweep an empty queue or a batch with only nonretryable failures", async () => {
    const h = harness({ execute: async () => { throw Object.assign(new Error("bad"), { nonRetryable: true }) } })
    await start(h.core)
    await enqueue(h.core, "a.md")
    await start(h.core)
    expect(h.onDrain).not.toHaveBeenCalled()
  })

  it("does not sweep while a successful batch still has a pending retry", async () => {
    const h = harness()
    h.execute.mockResolvedValueOnce(["wiki/a.md"]).mockRejectedValueOnce(new Error("retry"))
    await enqueue(h.core, "a.md", "b.md")
    await start(h.core)
    expect(h.onDrain).not.toHaveBeenCalled()
    await vi.advanceTimersByTimeAsync(3_000)
    expect(h.onDrain).toHaveBeenCalledTimes(1)
  })

  it("does not spend review tokens while paused", async () => {
    const running = gate()
    const h = harness({ execute: () => running.promise })
    await enqueue(h.core, "a.md")
    await start(h.core)
    const pausing = h.core.applyCommand(record({ type: "pause" }))
    await flush()
    running.resolve(["wiki/stale.md"])
    await pausing
    await start(h.core)
    expect(h.onDrain).not.toHaveBeenCalled()
  })

  it("aborts and drains an active review sweep before acknowledging pause", async () => {
    const sweep = gate()
    const h = harness({ onDrain: async () => { await sweep.promise } })
    await enqueue(h.core, "a.md")
    await start(h.core)
    const pause = record({ type: "pause" })
    const pausing = h.core.applyCommand(pause)
    await flush()
    expect(h.onDrain.mock.calls[0][0].aborted).toBe(true)
    expect(h.core.snapshot().appliedCommandIds).not.toContain(pause.commandId)
    sweep.resolve([])
    await pausing
    expect(h.core.snapshot().appliedCommandIds).toContain(pause.commandId)
  })

  it("reports sweep failure without rerunning a completed ingest", async () => {
    const h = harness({ onDrain: async () => { throw new Error("sweep unavailable") } })
    await enqueue(h.core, "a.md")
    await start(h.core)
    expect(h.core.snapshot().tasks[0].status).toBe("done")
    expect(h.onError).toHaveBeenCalledWith(expect.objectContaining({ message: "sweep unavailable" }))
    await start(h.core)
    expect(h.onDrain).toHaveBeenCalledTimes(1)
  })
})

describe("ingest queue retained facade and explicit page cleanup contracts", () => {
  it("enqueues inactive-project work through its own durable command endpoint", async () => {
    const ids = await facade.enqueueInactiveProjectBatch("project-b", "/project-b", [
      { sourcePath: "raw/sources/a.md", folderContext: "background" },
    ])
    expect(ids).toHaveLength(1)
    expect(browser.send).toHaveBeenCalledWith("project-b", { type: "enqueue", tasks: [{ id: ids[0], kind: "ingest", payload: { sourcePath: "raw/sources/a.md", folderContext: "background" } }] })
    expect(browser.refresh).not.toHaveBeenCalled()
  })

  it("allows a later inactive enqueue after a failed command send", async () => {
    browser.send.mockRejectedValueOnce(new Error("disk full"))
    const files = [{ sourcePath: "a.md", folderContext: "" }]
    await expect(facade.enqueueInactiveProjectBatch("project-b", "/project-b", files)).rejects.toThrow("disk full")
    expect(await facade.enqueueInactiveProjectBatch("project-b", "/project-b", files)).toHaveLength(1)
    expect(browser.send).toHaveBeenCalledTimes(2)
  })

  it("returns a distinct pending rerun ID when the source is already processing", async () => {
    browser.tasks = [task("active", "processing", { sourcePath: "a.md" })]
    const id = await facade.enqueueIngest("project-a", "a.md")
    expect(id).not.toBe("active")
    expect(browser.send).toHaveBeenCalledWith("project-a", { type: "enqueue", tasks: [{ id, kind: "ingest", payload: { sourcePath: "a.md", folderContext: "" } }] })
  })

  it("notifies a view subscriber only until it unsubscribes", async () => {
    const view = await vi.importActual<typeof import("./ingest-queue-view")>("./ingest-queue-view")
    const listener = vi.fn()
    const unsubscribe = view.subscribeQueueSnapshot(listener)
    try {
      expect(listener).toHaveBeenCalledTimes(1)
      view.clearQueueView()
      expect(listener).toHaveBeenCalledTimes(2)
      unsubscribe()
      view.clearQueueView()
      expect(listener).toHaveBeenCalledTimes(2)
    } finally { unsubscribe() }
  })

  it("contains a throwing view subscriber and still notifies healthy subscribers", async () => {
    const view = await vi.importActual<typeof import("./ingest-queue-view")>("./ingest-queue-view")
    const broken = vi.fn()
    const healthy = vi.fn()
    const warning = vi.spyOn(console, "warn").mockImplementation(() => {})
    const unsubscribeBroken = view.subscribeQueueSnapshot(broken)
    const unsubscribeHealthy = view.subscribeQueueSnapshot(healthy)
    try {
      broken.mockImplementation(() => { throw new Error("subscriber failed") })
      expect(() => view.clearQueueView()).not.toThrow()
      expect(healthy).toHaveBeenCalledTimes(2)
      expect(warning).toHaveBeenCalled()
    } finally {
      unsubscribeBroken()
      unsubscribeHealthy()
      warning.mockRestore()
    }
  })

  it("counts all queue statuses and returns only completed rows", () => {
    browser.tasks = [task("a"), task("b", "processing"), task("c", "done"), task("d", "failed"), task("e", "cancelled")]
    expect(facade.getQueueSummary()).toMatchObject({ pending: 1, processing: 1, completed: 1, failed: 1, cancelled: 1, total: 5 })
    expect(facade.getCompletedTasks().map(({ id }) => id)).toEqual(["c"])
  })

  it("filters source operations to ingest tasks", async () => {
    const rebuild = {
      ...task("rebuild", "pending"),
      kind: "review-rebuild" as const,
      payload: { items: [{ id: "r1", type: "confirm", title: "T", description: "D" }] },
    }
    const dedup = { ...task("dedup", "processing"), kind: "dedup-merge" as const, payload: {} }
    browser.tasks = [task("ingest"), rebuild, dedup]
    expect(await facade.reingestTask("rebuild")).toBe(false)
    expect(await facade.movePendingTask("rebuild", "up")).toBe(false)
    browser.tasks = [task("ingest"), task("ingest-2")]
    expect(await facade.movePendingTask("ingest-2", "up")).toBe(true)
    expect(browser.send).toHaveBeenLastCalledWith("project-a", { type: "move", taskId: "ingest-2", toIndex: 0 })
  })

  it("enqueues a review-rebuild task for selected snapshot items and rejects while one is processing", async () => {
    const items = [{ id: "r1", type: "confirm" as const, title: "T", description: "D", affectedPages: ["wiki/a.md"] }]
    browser.tasks = []
    const id = await facade.enqueueReviewRebuild("project-a", items)
    expect(browser.send).toHaveBeenCalledWith("project-a", {
      type: "enqueue",
      tasks: [{ id, kind: "review-rebuild", payload: { items } }],
    })
    browser.tasks = [{
      ...task(id, "processing"),
      kind: "review-rebuild",
      payload: { items },
    }]
    await expect(facade.enqueueReviewRebuild("project-a", items)).rejects.toThrow("already running")
  })

  it("filters removal and retry selections to stopped rows and returns selected counts", async () => {
    browser.tasks = [task("a", "processing"), task("b", "failed"), task("c", "cancelled"), task("d")]
    expect(await facade.removeTasks(["a", "b", "c", "d", "missing"])).toBe(2)
    expect(browser.send).toHaveBeenLastCalledWith("project-a", { type: "remove", taskIds: ["b", "c"] })
    expect(await facade.retryTasks(["c", "b", "b", "a"])).toBe(2)
    expect(browser.send).toHaveBeenLastCalledWith("project-a", { type: "retry", taskIds: ["b", "c"] })
    expect(await facade.removeTask("a")).toBe(false)
    expect(await facade.removeTasks([])).toBe(0)
  })

  it("includes pending LLM-banner rows in retry selections", async () => {
    const banner = "LLM not configured — set an ingest model in Settings, then resume"
    browser.tasks = [
      task("banner", "pending", { error: banner }),
      task("plain", "pending", { error: "network timeout" }),
      task("dedup", "pending", { error: "LLM not configured — set API key in Settings" }),
      task("failed", "failed"),
    ]
    expect(await facade.retryAllStoppedTasks()).toBe(2)
    expect(browser.send).toHaveBeenLastCalledWith("project-a", { type: "retry", taskIds: ["banner", "failed"] })
    expect(await facade.retryTasks(["banner", "plain", "dedup"])).toBe(1)
    expect(browser.send).toHaveBeenLastCalledWith("project-a", { type: "retry", taskIds: ["banner"] })
    expect(await facade.retryTasks(["plain", "dedup"])).toBe(0)
    expect(browser.send).toHaveBeenCalledTimes(2)
  })

  it("keeps the dock count equal to the facade count on the same queue", async () => {
    const banner = "LLM not configured — set an ingest model in Settings, then resume"
    browser.tasks = [
      task("banner", "pending", { error: banner }),
      task("plain", "pending", { error: "network timeout" }),
      task("queued", "pending"),
      task("failed", "failed"),
      task("cancelled", "cancelled"),
      task("active", "processing"),
    ]
    expect(await facade.retryAllStoppedTasks()).toBe(3)
    expect(browser.tasks.filter((task) => isRestartableRow(task))).toHaveLength(3)
  })

  it("keeps retained rows selected and preserves Set identity for unchanged membership", () => {
    const selected = new Set(["kept", "removed"])
    expect([...facade.retainQueuedSelection(selected, [task("kept")])]).toEqual(["kept"])
    const unchanged = new Set(["kept"])
    expect(facade.retainQueuedSelection(unchanged, [task("kept")])).toBe(unchanged)
    browser.tasks = [task("active", "processing"), task("pending")]
    expect(facade.hasActiveRun("active")).toBe(true)
    expect(facade.hasActiveRun("pending")).toBe(false)
  })

  it("sends clearCompleted even when only failed or cancelled rows remain", async () => {
    browser.tasks = [task("failed", "failed"), task("cancelled", "cancelled")]
    await facade.clearCompletedTasks()
    expect(browser.send).toHaveBeenCalledWith("project-a", { type: "clearCompleted" })
  })

  it("returns zero for empty retry selections and rejects reruns of active or missing rows", async () => {
    browser.tasks = [task("active", "processing"), task("pending")]
    expect(await facade.retryAllFailedTasks()).toBe(0)
    expect(await facade.retryAllStoppedTasks()).toBe(0)
    expect(await facade.reingestTask("active")).toBe(false)
    expect(await facade.reingestTask("pending")).toBe(false)
    expect(await facade.reingestTask("missing")).toBe(false)
    expect(browser.send).not.toHaveBeenCalled()
  })

  it("deletes a source using cancellation and removal checkpoints in order", async () => {
    browser.tasks = [task("a", "pending", { sourcePath: "raw/sources/a.md" }), task("b")]
    expect(await facade.discardTasksForSources([`${process.cwd().replace(/\\/g, "/")}/raw/sources/a.md`])).toBe(1)
    expect(browser.send.mock.calls).toEqual([["project-a", { type: "cancel", taskIds: ["a"] }], ["project-a", { type: "remove", taskIds: ["a"] }]])
    expect(browser.wait).toHaveBeenCalledTimes(2)
  })

  it.each([
    ["/proj", "wiki/concepts/a.md", "/proj/wiki/concepts/a.md"],
    ["/proj", "/elsewhere/wiki/entities/a.md", "/elsewhere/wiki/entities/a.md"],
    ["C:/proj", "wiki\\concepts\\a.md", "C:/proj/wiki\\concepts\\a.md"],
  ])("delegates explicit cleanup from %s for %s to the page cascade", async (root, source, expected) => {
    await facade.cleanupWrittenFiles(root, [source])
    expect(browser.cascade).toHaveBeenCalledWith(root, expected)
  })

  it("continues explicit cleanup after filesystem or embedding cascade failure", async () => {
    browser.cascade.mockRejectedValueOnce(new Error("ENOENT")).mockRejectedValueOnce(new Error("lancedb unavailable"))
    await facade.cleanupWrittenFiles("/proj", ["wiki/a.md", "wiki/b.md", "wiki/c.md"])
    expect(browser.cascade).toHaveBeenCalledTimes(3)
    expect(browser.cascade).toHaveBeenLastCalledWith("/proj", "/proj/wiki/c.md")
  })
})
