import { afterEach, describe, expect, it, vi } from "vitest"
import {
  TaskQueueCore,
  backoffDelayMs,
  createTaskKindHandlers,
  type QueueSnapshot,
  type QueueTask,
  type TaskExecution,
  type TaskExecutor,
  type TaskKind,
} from "../task-queue-core"
import type { InboxCommandRecord, IngestCommand, QueueTaskInput } from "./protocol"

function deferred<T = void>() {
  let resolve!: (value: T | PromiseLike<T>) => void
  const promise = new Promise<T>((done) => { resolve = done })
  return { promise, resolve }
}

let commandId = 0
function record(command: IngestCommand, id = `command-${++commandId}`): InboxCommandRecord {
  return { commandId: id, idempotencyKey: id, command, ts: Date.now() }
}

const cores: TaskQueueCore[] = []
type ExecutorMap = Partial<Record<TaskKind, TaskExecutor>>
function makeCore(options: {
  id?: string
  ready?: () => Promise<boolean>
  executor?: (execution: TaskExecution) => Promise<unknown>
  executors?: ExecutorMap
  persist?: (snapshot: QueueSnapshot) => Promise<void>
  cleanup?: (task: QueueTask, signal: AbortSignal) => Promise<void>
  onDrain?: (signal: AbortSignal) => Promise<void>
  random?: () => number
} = {}) {
  const persisted: QueueSnapshot[] = []
  const cleanup = vi.fn(options.cleanup ?? (async () => {}))
  const executor = vi.fn(options.executor ?? (async () => ["wiki/concepts/test.md"]))
  const executors: ExecutorMap = options.executors ?? {
    ingest: (execution) => executor(execution),
    "review-rebuild": async () => ({ ok: true }),
    "dedup-merge": async () => ({ mergedInto: "a", pages: [] }),
  }
  const core = new TaskQueueCore({ id: options.id ?? "project-a", path: process.cwd() }, {
    handlers: createTaskKindHandlers(process.cwd()),
    executors,
    canExecute: options.ready ?? (async () => true),
    persist: options.persist ?? (async (snapshot) => { persisted.push(snapshot) }),
    cleanup,
    onDrain: options.onDrain,
    random: options.random,
  })
  cores.push(core)
  return { core, executor, persisted, cleanup }
}

function ingest(sourcePath: string, folderContext = ""): QueueTaskInput {
  return { kind: "ingest", payload: { sourcePath, folderContext } }
}

function reviewRebuild(items = 1): QueueTaskInput {
  return {
    kind: "review-rebuild",
    payload: {
      items: Array.from({ length: items }, (_, index) => ({
        id: `item-${index}`,
        type: "confirm",
        title: `Title ${index}`,
        description: "Description",
      })),
    },
  }
}

function dedup(group: string[], canonicalSlug = group[0], name?: string): QueueTaskInput {
  return {
    id: name,
    kind: "dedup-merge",
    payload: {
      group: { slugs: group, confidence: "high", reason: "test" },
      canonicalSlug,
    },
  }
}

function taskPayloadSource(task: QueueTask): string {
  if (task.kind !== "ingest" || typeof task.payload !== "object" || task.payload === null
    || !("sourcePath" in task.payload) || typeof task.payload.sourcePath !== "string") {
    throw new Error("missing ingest sourcePath")
  }
  return task.payload.sourcePath
}

async function waitForStatus(core: TaskQueueCore, status: string) {
  await vi.waitFor(() => expect(core.snapshot().tasks[0]?.status).toBe(status))
}

afterEach(async () => {
  await Promise.all(cores.splice(0).map((core) => core.shutdown().catch(() => {})))
  vi.useRealTimers()
})

describe("project task queue core", () => {
  it("replays a complete command sequence once even when enqueue follows cancellation", async () => {
    const { core, persisted } = makeCore()
    const enqueue = record({ type: "enqueue", tasks: [{ ...ingest("raw/sources/a.txt"), id: "chosen-id" }] })
    await core.applyCommand(enqueue)
    const cancel = record({ type: "cancel", taskIds: ["chosen-id"] })
    const retry = record({ type: "retry", taskIds: ["chosen-id"] })
    const pause = record({ type: "pause" })
    for (const command of [cancel, retry, pause, enqueue, cancel, retry, pause]) await core.applyCommand(command)
    expect(core.snapshot().tasks).toHaveLength(1)
    expect(core.snapshot().tasks[0]).toMatchObject({ id: "chosen-id", status: "pending" })
    expect(persisted).toHaveLength(4)
    const restored = makeCore().core
    restored.restore(persisted[persisted.length - 1])
    for (const command of [enqueue, cancel, retry, pause]) await restored.applyCommand(command)
    expect(restored.snapshot()).toMatchObject({ revision: 4, userPaused: true, version: 2 })
  })

  it("executes a real injected executor once and retains completed rows only in session", async () => {
    const { core, executor, persisted } = makeCore()
    await core.applyCommand(record({ type: "enqueue", tasks: [ingest("raw/sources/a.txt")] }))
    await core.kick()
    await waitForStatus(core, "done")
    expect(executor).toHaveBeenCalledTimes(1)
    expect(core.snapshot().tasks[0].result).toEqual(["wiki/concepts/test.md"])
    expect(persisted[persisted.length - 1].tasks).toEqual([])
  })

  it("migrates legacy array snapshots and interrupted processing without losing failed rows", () => {
    const { core } = makeCore()
    core.restore([
      { id: "a", projectId: "project-a", sourcePath: "raw/sources/a.txt", status: "processing", retryCount: 2 },
      { id: "b", projectId: "project-a", sourcePath: "raw/sources/b.txt", status: "failed", retryCount: 3 },
      { id: "c", projectId: "other", sourcePath: "raw/sources/c.txt", status: "pending" },
    ])
    expect(core.snapshot().version).toBe(2)
    expect(core.snapshot().tasks.map((task) => [task.id, task.kind, task.status, task.retryCount, taskPayloadSource(task)])).toEqual([
      ["a", "ingest", "pending", 2, "raw/sources/a.txt"],
      ["b", "ingest", "failed", 3, "raw/sources/b.txt"],
    ])
    expect(core.snapshot().tasks[0]).not.toHaveProperty("sourcePath")
  })

  it("rejects corrupt and escaping persisted source paths", () => {
    const { core } = makeCore()
    expect(() => core.restore({ tasks: "bad" })).toThrow("Invalid ingest queue")
    expect(() => core.restore([{ id: "a", sourcePath: "../outside.txt", status: "pending" }])).toThrow("outside project")
  })

  it("labels held tasks and ignores duplicate review rebuild payloads while processing", async () => {
    const gate = deferred<unknown>()
    const { core } = makeCore({
      executor: () => gate.promise,
      executors: { "review-rebuild": () => gate.promise },
    })
    await core.applyCommand(record({ type: "enqueue", tasks: [reviewRebuild(1)] }))
    await core.kick()
    expect(core.snapshot().tasks[0].status).toBe("processing")
    await core.applyCommand(record({ type: "enqueue", tasks: [reviewRebuild(2)] }))
    expect(core.snapshot().tasks).toHaveLength(1)
    expect(core.snapshot().tasks[0].status).toBe("processing")
    gate.resolve({ ok: true })
    await waitForStatus(core, "done")
  })

  it("validates an entire enqueue batch before applying any of it", async () => {
    const { core } = makeCore()
    await expect(core.applyCommand(record({ type: "enqueue", tasks: [
      ingest("raw/sources/good.txt"),
      ingest("../../outside.txt"),
    ] }))).rejects.toThrow("outside project")
    expect(core.snapshot().tasks).toEqual([])
    expect(core.snapshot().appliedCommandIds).toEqual([])

    await expect(core.applyCommand(record({ type: "enqueue", tasks: [
      ingest("raw/sources/good.txt"),
      { kind: "review-rebuild", payload: { items: [] } },
    ] }))).rejects.toThrow("non-empty items")
    await expect(core.applyCommand(record({ type: "enqueue", tasks: [
      dedup(["a", "b"], "missing"),
    ] }))).rejects.toThrow("canonicalSlug")
    expect(core.snapshot().tasks).toEqual([])
  })

  it("keeps two projects independent while one is paused", async () => {
    const a = makeCore({ id: "a" })
    const b = makeCore({ id: "b" })
    await a.core.applyCommand(record({ type: "pause" }))
    for (const { core } of [a, b]) await core.applyCommand(record({ type: "enqueue", tasks: [ingest("raw/sources/test.txt")] }))
    await Promise.all([a.core.kick(), b.core.kick()])
    await waitForStatus(b.core, "done")
    expect(a.core.snapshot().tasks[0].status).toBe("pending")
    expect(a.executor).not.toHaveBeenCalled()
  })

  it("blocks on missing LLM and recovers on config refresh without overriding user pause", async () => {
    let ready = false
    const { core, executor } = makeCore({ ready: async () => ready })
    await core.applyCommand(record({ type: "enqueue", tasks: [ingest("raw/sources/a.txt")] }))
    await core.kick()
    expect(core.snapshot()).toMatchObject({ blockedOnLlmConfig: true, userPaused: false, paused: true })
    await core.applyCommand(record({ type: "pause" }))
    ready = true
    await core.applyCommand(record({ type: "reloadConfig", configRevision: 2 }))
    await core.kick()
    expect(executor).not.toHaveBeenCalled()
    await core.applyCommand(record({ type: "resume" }))
    await core.kick()
    await waitForStatus(core, "done")
  })

  it("honors concurrency and permits only one pending rerun per processing source", async () => {
    const gate = deferred<unknown>()
    const { core, executor } = makeCore({ executor: () => gate.promise })
    await core.applyCommand(record({ type: "setLimit", n: 2 }))
    await core.applyCommand(record({ type: "enqueue", tasks: [
      ingest("raw/sources/a.txt"), ingest("raw/sources/b.txt"), ingest("raw/sources/c.txt"),
    ] }))
    await core.kick()
    expect(executor).toHaveBeenCalledTimes(2)
    for (let index = 0; index < 3; index += 1) {
      await core.applyCommand(record({ type: "enqueue", tasks: [ingest("raw/sources/a.txt")] }))
    }
    expect(core.snapshot().tasks.filter((task) => taskPayloadSource(task).endsWith("a.txt"))).toHaveLength(2)
    gate.resolve(["wiki/a.md"])
    await vi.waitFor(() => expect(core.snapshot().tasks.every((task) => task.status === "done")).toBe(true))
  })

  it("deduplicates dedup-merge tasks by order-independent group key and holds different keys apart", async () => {
    const gates = [deferred<unknown>(), deferred<unknown>()]
    let calls = 0
    const { core } = makeCore({
      ready: async () => true,
      executors: { "dedup-merge": () => gates[calls++].promise },
    })
    await core.applyCommand(record({ type: "enqueue", tasks: [
      { ...dedup(["a", "B"], "a"), id: "first" },
    ] }))
    await core.kick()
    expect(core.snapshot().tasks[0].status).toBe("processing")
    // Same group while running: single-flight, no duplicate row.
    await core.applyCommand(record({ type: "enqueue", tasks: [dedup(["b", "A"], "b")] }))
    expect(core.snapshot().tasks).toHaveLength(1)
    // Different group queues behind.
    await core.applyCommand(record({ type: "enqueue", tasks: [dedup(["c", "d"], "c")] }))
    expect(core.snapshot().tasks).toHaveLength(2)
    gates[0].resolve({ mergedInto: "a", pages: [] })
    await vi.waitFor(() => expect(calls).toBe(2))
    gates[1].resolve({ mergedInto: "c", pages: [] })
    await vi.waitFor(() => expect(core.snapshot().tasks.every((task) => task.status === "done")).toBe(true))
  })

  it("holds restored dedup-merge backlog for both v2 and legacy snapshots", async () => {
    const { core, executor } = makeCore({
      executors: {
        ingest: async () => ["wiki/a.md"],
        "dedup-merge": async () => ({ mergedInto: "a", pages: [] }),
      },
    })
    core.restore({
      version: 2,
      tasks: [
        { id: "d2", projectId: "project-a", kind: "dedup-merge", payload: dedup(["a", "b"]).payload, status: "pending", addedAt: 1, error: null, retryCount: 0 },
        { id: "ing", projectId: "project-a", kind: "ingest", payload: ingest("raw/sources/x.md").payload, status: "pending", addedAt: 2, error: null, retryCount: 0 },
      ],
    })
    const dedupTask = core.snapshot().tasks.find((task) => task.id === "d2")
    expect(dedupTask?.held).toBe(true)
    await core.kick()
    await vi.waitFor(() => expect(core.snapshot().tasks.find((task) => task.id === "ing")?.status).toBe("done"))
    expect(executor).not.toHaveBeenCalled()
    expect(core.snapshot().tasks.find((task) => task.id === "d2")?.held).toBe(true)

    await core.applyCommand(record({ type: "clearHeld" }))
    expect(core.snapshot().tasks.find((task) => task.id === "d2")?.held).toBeUndefined()
    await core.kick()
    await vi.waitFor(() => expect(core.snapshot().tasks.find((task) => task.id === "d2")?.status).toBe("done"))
  })

  it("marks dedup-merge tasks restored from legacy imports as held pending backlog", async () => {
    const { core, executor } = makeCore({
      executors: { "dedup-merge": async () => ({ mergedInto: "a", pages: [] }) },
    })
    core.restore({
      tasks: [{
        id: "legacy-dedup",
        projectId: "project-a",
        kind: "dedup-merge",
        payload: dedup(["a", "b"]).payload,
        status: "processing",
        addedAt: 1,
        error: null,
        retryCount: 0,
      }],
    })
    expect(core.snapshot().tasks[0]).toMatchObject({ id: "legacy-dedup", status: "pending", held: true })
    await core.kick()
    expect(executor).not.toHaveBeenCalled()
  })

  it("retry and same-key enqueue release held dedup-merge tasks while clearHeld only affects dedup", async () => {
    const { core } = makeCore({
      executors: {
        ingest: async () => ["wiki/a.md"],
        "dedup-merge": async () => ({ mergedInto: "a", pages: [] }),
        "review-rebuild": async () => ({ ok: true }),
      },
    })
    core.restore([
      {
        id: "d1", kind: "dedup-merge", payload: dedup(["a", "b"]).payload,
        status: "pending", addedAt: 1, error: null, retryCount: 0,
      },
      {
        id: "d2", kind: "dedup-merge", payload: dedup(["c", "d"]).payload,
        status: "pending", addedAt: 2, error: null, retryCount: 0,
      },
    ])
    await core.applyCommand(record({ type: "retry", taskIds: ["d1"] }))
    expect(core.snapshot().tasks.find((task) => task.id === "d1")?.held).toBeUndefined()
    expect(core.snapshot().tasks.find((task) => task.id === "d2")?.held).toBe(true)
    await core.applyCommand(record({ type: "enqueue", tasks: [dedup(["d", "c"], "d")] }))
    expect(core.snapshot().tasks.find((task) => task.id === "d2")?.held).toBeUndefined()
    expect(core.snapshot().tasks.filter((task) => task.kind === "dedup-merge")).toHaveLength(2)
  })

  it("withholds cancellation checkpoint until aborted executor has released its writes", async () => {
    const drained = deferred<unknown>()
    const { core, persisted } = makeCore({ executor: () => drained.promise })
    await core.applyCommand(record({ type: "enqueue", tasks: [ingest("raw/sources/a.txt")] }))
    await core.kick()
    const cancel = record({ type: "cancelAll" })
    const cancellation = core.applyCommand(cancel)
    await vi.waitFor(() => expect(core.snapshot().tasks[0].status).toBe("cancelled"))
    // The dock learns about the cancellation from the published snapshot, so the
    // interim save must land before the drain resolves.
    await vi.waitFor(() => expect(persisted.some((snapshot) => snapshot.tasks[0]?.status === "cancelled")).toBe(true))
    expect(core.snapshot().appliedCommandIds).not.toContain(cancel.commandId)
    drained.resolve(["wiki/a.md"])
    await cancellation
    expect(core.snapshot().appliedCommandIds).toContain(cancel.commandId)
    expect(core.snapshot().tasks[0].status).toBe("cancelled")
  })

  it("cancels every kind in one cancelAll and publishes cancelled rows before the drain barrier", async () => {
    const gates = [deferred<unknown>(), deferred<unknown>()]
    const { core } = makeCore({
      executors: {
        ingest: () => gates[0].promise,
        "review-rebuild": () => gates[1].promise,
        "dedup-merge": () => gates[0].promise,
      },
    })
    await core.applyCommand(record({ type: "setLimit", n: 2 }))
    await core.applyCommand(record({ type: "enqueue", tasks: [
      ingest("raw/sources/a.txt"),
      reviewRebuild(1),
      { ...dedup(["a", "b"]), id: "dedup-1" },
    ] }))
    await core.kick()
    expect(core.snapshot().tasks.filter((task) => task.status === "processing")).toHaveLength(2)
    const cancel = record({ type: "cancelAll" })
    const cancellation = core.applyCommand(cancel)
    await vi.waitFor(() => expect(core.snapshot().tasks.every((task) => task.status === "cancelled")).toBe(true))
    expect(core.snapshot().tasks.map((task) => task.kind)).toEqual(["ingest", "review-rebuild", "dedup-merge"])
    expect(core.snapshot().appliedCommandIds).not.toContain(cancel.commandId)
    gates.forEach((gate) => gate.resolve({ ok: true }))
    await cancellation
    expect(core.snapshot().appliedCommandIds).toContain(cancel.commandId)
  })

  it("does not let the cancelled attempt overwrite a newly retried task", async () => {
    const drained = deferred<unknown>()
    const { core, executor } = makeCore({ executor: () => drained.promise })
    await core.applyCommand(record({ type: "enqueue", tasks: [ingest("raw/sources/a.txt")] }))
    await core.kick()
    const cancellation = core.applyCommand(record({ type: "cancelAll" }))
    await vi.waitFor(() => expect(core.snapshot().tasks[0].status).toBe("cancelled"))
    const id = core.snapshot().tasks[0].id
    await core.applyCommand(record({ type: "retry", taskIds: [id] }))
    drained.resolve(["wiki/a.md"])
    await cancellation
    await core.kick()
    await waitForStatus(core, "done")
    expect(executor).toHaveBeenCalledTimes(2)
  })

  it("reingest, move and remove only apply to ingest tasks", async () => {
    const { core, cleanup, executor } = makeCore({
      executor: async () => ["wiki/a.md"],
    })
    await core.applyCommand(record({ type: "enqueue", tasks: [
      ingest("raw/sources/a.txt"),
      { ...reviewRebuild(1), id: "rebuild-1" },
      { ...dedup(["a", "b"]), id: "dedup-1" },
    ] }))
    await core.applyCommand(record({ type: "move", taskId: "rebuild-1", toIndex: 0 }))
    expect(core.snapshot().tasks.map((task) => task.id)[0]).toBe(core.snapshot().tasks.find((task) => task.kind === "ingest")?.id)
    await core.applyCommand(record({ type: "remove", taskIds: ["rebuild-1", "dedup-1"] }))
    expect(core.snapshot().tasks).toHaveLength(3)
    await core.applyCommand(record({ type: "reingest", taskId: "rebuild-1" }))
    await core.applyCommand(record({ type: "reingest", taskId: "dedup-1" }))
    expect(cleanup).not.toHaveBeenCalled()
    expect(core.snapshot().tasks).toHaveLength(3)
    await core.applyCommand(record({ type: "clearCompleted" }))
    await core.kick()
    await vi.waitFor(() => expect(core.snapshot().tasks.every((task) => task.kind !== "ingest" || task.status === "done")).toBe(true))
    expect(executor).toHaveBeenCalled()
  })

  it("retries at 3/6/12 seconds and stops after three retries", async () => {
    vi.useFakeTimers()
    const { core, executor } = makeCore({ executor: async () => { throw new Error("temporary") }, random: () => 0.5 })
    await core.applyCommand(record({ type: "enqueue", tasks: [ingest("raw/sources/a.txt")] }))
    await core.kick()
    await vi.advanceTimersByTimeAsync(0)
    for (const delay of [3_000, 6_000, 12_000]) await vi.advanceTimersByTimeAsync(delay)
    expect(executor).toHaveBeenCalledTimes(4)
    expect(core.snapshot().tasks[0]).toMatchObject({ status: "failed", retryCount: 3, error: "temporary" })
  })

  it("does not retry explicit nonretryable errors", async () => {
    const { core } = makeCore({ executor: async () => { throw Object.assign(new Error("bad input"), { nonRetryable: true }) } })
    await core.applyCommand(record({ type: "enqueue", tasks: [ingest("raw/sources/a.txt")] }))
    await core.kick()
    await waitForStatus(core, "failed")
    expect(core.snapshot().tasks[0].retryCount).toBe(0)
  })

  it("halts dispatch on persistence failure without acknowledging the command", async () => {
    const { core, executor } = makeCore({ persist: async () => { throw new Error("disk full") } })
    await expect(core.applyCommand(record({ type: "enqueue", tasks: [ingest("raw/sources/a.txt")] }))).rejects.toThrow("disk full")
    await core.kick()
    expect(executor).not.toHaveBeenCalled()
  })

  it("shutdown aborts all tasks and persists interrupted processing as pending", async () => {
    const { core, persisted } = makeCore({ executor: ({ signal }) => new Promise((resolve) => {
      signal.addEventListener("abort", () => resolve(["wiki/a.md"]), { once: true })
    }) })
    await core.applyCommand(record({ type: "enqueue", tasks: [ingest("raw/sources/a.txt")] }))
    await core.kick()
    await core.shutdown()
    expect(persisted[persisted.length - 1].tasks[0].status).toBe("pending")
  })

  it("computes bounded jitter around exponential retry delays", () => {
    expect(backoffDelayMs(1, () => 0)).toBe(1_500)
    expect(backoffDelayMs(2, () => 0.5)).toBe(6_000)
    expect(backoffDelayMs(3, () => 1)).toBe(18_000)
  })

  it("publishes partial results through onResult and final result on completion", async () => {
    const { core } = makeCore({
      executors: {
        "review-rebuild": async (execution) => {
          await execution.onResult({ phase: "rules", done: 0, total: 2 })
          await execution.onResult({ phase: "llm", done: 1, total: 2 })
          return { phase: "done", done: 2, total: 2, counts: { ruleDeleted: 0, llmDeleted: 0, updated: 0, kept: 2, unprocessed: 0 } }
        },
      },
    })
    await core.applyCommand(record({ type: "enqueue", tasks: [reviewRebuild(2)] }))
    await core.kick()
    await waitForStatus(core, "done")
    expect(core.snapshot().tasks[0].result).toMatchObject({ phase: "done", done: 2, total: 2 })
  })

  it("resumes legacy persisted cleanup intent and checkpoints completion before execution continues", async () => {
    const gate = deferred<unknown>()
    let cleanupRequired = false
    const { core, persisted } = makeCore({ executor: async (execution) => {
      cleanupRequired = execution.task.needsCleanup === true
      if (cleanupRequired) await execution.onCleanupComplete!()
      return gate.promise
    } })
    core.restore([{ id: "old", sourcePath: "raw/sources/a.txt", status: "pending", needsCleanup: true }])
    await core.kick()
    await vi.waitFor(() => expect(persisted.length).toBeGreaterThan(0))
    expect(cleanupRequired).toBe(true)
    await vi.waitFor(() => expect(persisted[persisted.length - 1].tasks[0].needsCleanup).toBeUndefined())
    gate.resolve(["wiki/a.md"])
    await waitForStatus(core, "done")
  })

  it("runs ingest cleanup before restarting a completed ingest row", async () => {
    const cleanup = vi.fn(async (_task: QueueTask, _signal: AbortSignal) => {})
    const { core } = makeCore({ cleanup })
    await core.applyCommand(record({ type: "enqueue", tasks: [ingest("raw/sources/a.txt")] }))
    await core.kick()
    await waitForStatus(core, "done")
    const id = core.snapshot().tasks[0].id
    await core.applyCommand(record({ type: "reingest", taskId: id }))
    expect(cleanup).toHaveBeenCalledTimes(1)
    const cleanedTask = cleanup.mock.calls[0][0]
    expect(cleanedTask.kind).toBe("ingest")
    expect(taskPayloadSource(cleanedTask)).toBe("raw/sources/a.txt")
  })
})
