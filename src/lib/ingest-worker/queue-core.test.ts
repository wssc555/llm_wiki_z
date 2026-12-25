import { afterEach, describe, expect, it, vi } from "vitest"
import { IngestQueueCore, backoffDelayMs, type IngestExecution, type QueueSnapshot } from "../ingest-queue-core"
import type { InboxCommandRecord, IngestCommand } from "./protocol"

function deferred<T = void>() {
  let resolve!: (value: T | PromiseLike<T>) => void
  const promise = new Promise<T>((done) => { resolve = done })
  return { promise, resolve }
}

let commandId = 0
function record(command: IngestCommand, id = `command-${++commandId}`): InboxCommandRecord {
  return { commandId: id, idempotencyKey: id, command, ts: Date.now() }
}

const cores: IngestQueueCore[] = []
function makeCore(options: {
  id?: string
  ready?: () => Promise<boolean>
  execute?: (execution: IngestExecution) => Promise<string[]>
  persist?: (snapshot: QueueSnapshot) => Promise<void>
  random?: () => number
} = {}) {
  const persisted: QueueSnapshot[] = []
  const execute = vi.fn(options.execute ?? (async () => ["wiki/concepts/test.md"]))
  const core = new IngestQueueCore({ id: options.id ?? "project-a", path: process.cwd() }, {
    execute,
    canExecute: options.ready ?? (async () => true),
    persist: options.persist ?? (async (snapshot) => { persisted.push(snapshot) }),
    random: options.random,
  })
  cores.push(core)
  return { core, execute, persisted }
}

async function waitForStatus(core: IngestQueueCore, status: string) {
  await vi.waitFor(() => expect(core.snapshot().tasks[0]?.status).toBe(status))
}

afterEach(async () => {
  await Promise.all(cores.splice(0).map((core) => core.shutdown().catch(() => {})))
  vi.useRealTimers()
})

describe("project ingest queue core", () => {
  it("replays a complete command sequence once even when enqueue follows cancellation", async () => {
    const { core, persisted } = makeCore()
    const enqueue = record({ type: "enqueue", tasks: [{ sourcePath: "raw/sources/a.txt", id: "chosen-id" }] })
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
    expect(restored.snapshot()).toMatchObject({ revision: 4, userPaused: true })
  })

  it("executes real injected pipeline once and retains completed rows only in session", async () => {
    const { core, execute, persisted } = makeCore()
    await core.applyCommand(record({ type: "enqueue", tasks: [{ sourcePath: "raw/sources/a.txt" }] }))
    await core.kick()
    await waitForStatus(core, "done")
    expect(execute).toHaveBeenCalledTimes(1)
    expect(core.snapshot().tasks[0].writtenFiles).toEqual(["wiki/concepts/test.md"])
    expect(persisted[persisted.length - 1].tasks).toEqual([])
  })

  it("migrates legacy array snapshots and interrupted processing without losing failed rows", () => {
    const { core } = makeCore()
    core.restore([
      { id: "a", projectId: "project-a", sourcePath: "raw/sources/a.txt", status: "processing", retryCount: 2 },
      { id: "b", projectId: "project-a", sourcePath: "raw/sources/b.txt", status: "failed", retryCount: 3 },
      { id: "c", projectId: "other", sourcePath: "raw/sources/c.txt", status: "pending" },
    ])
    expect(core.snapshot().tasks.map((task) => [task.id, task.status, task.retryCount])).toEqual([
      ["a", "pending", 2], ["b", "failed", 3],
    ])
  })

  it("rejects corrupt and escaping persisted source paths", () => {
    const { core } = makeCore()
    expect(() => core.restore({ tasks: "bad" })).toThrow("Invalid ingest queue")
    expect(() => core.restore([{ id: "a", sourcePath: "../outside.txt", status: "pending" }])).toThrow("outside project")
  })

  it("validates an entire enqueue batch before applying any of it", async () => {
    const { core } = makeCore()
    await expect(core.applyCommand(record({ type: "enqueue", tasks: [
      { sourcePath: "raw/sources/good.txt" }, { sourcePath: "../../outside.txt" },
    ] }))).rejects.toThrow("outside project")
    expect(core.snapshot().tasks).toEqual([])
    expect(core.snapshot().appliedCommandIds).toEqual([])
  })

  it("keeps two projects independent while one is paused", async () => {
    const a = makeCore({ id: "a" })
    const b = makeCore({ id: "b" })
    await a.core.applyCommand(record({ type: "pause" }))
    for (const { core } of [a, b]) await core.applyCommand(record({ type: "enqueue", tasks: [{ sourcePath: "raw/sources/test.txt" }] }))
    await Promise.all([a.core.kick(), b.core.kick()])
    await waitForStatus(b.core, "done")
    expect(a.core.snapshot().tasks[0].status).toBe("pending")
    expect(a.execute).not.toHaveBeenCalled()
  })

  it("blocks on missing LLM and recovers on config refresh without overriding user pause", async () => {
    let ready = false
    const { core, execute } = makeCore({ ready: async () => ready })
    await core.applyCommand(record({ type: "enqueue", tasks: [{ sourcePath: "raw/sources/a.txt" }] }))
    await core.kick()
    expect(core.snapshot()).toMatchObject({ blockedOnLlmConfig: true, userPaused: false, paused: true })
    await core.applyCommand(record({ type: "pause" }))
    ready = true
    await core.applyCommand(record({ type: "reloadConfig", configRevision: 2 }))
    await core.kick()
    expect(execute).not.toHaveBeenCalled()
    await core.applyCommand(record({ type: "resume" }))
    await core.kick()
    await waitForStatus(core, "done")
  })

  it("honors concurrency and permits only one pending rerun per processing source", async () => {
    const gate = deferred<string[]>()
    const { core, execute } = makeCore({ execute: () => gate.promise })
    await core.applyCommand(record({ type: "setLimit", n: 2 }))
    await core.applyCommand(record({ type: "enqueue", tasks: [
      { sourcePath: "raw/sources/a.txt" }, { sourcePath: "raw/sources/b.txt" }, { sourcePath: "raw/sources/c.txt" },
    ] }))
    await core.kick()
    expect(execute).toHaveBeenCalledTimes(2)
    for (let index = 0; index < 3; index += 1) {
      await core.applyCommand(record({ type: "enqueue", tasks: [{ sourcePath: "raw/sources/a.txt" }] }))
    }
    expect(core.snapshot().tasks.filter((task) => task.sourcePath.endsWith("a.txt"))).toHaveLength(2)
    gate.resolve(["wiki/a.md"])
    await vi.waitFor(() => expect(core.snapshot().tasks.every((task) => task.status === "done")).toBe(true))
  })

  it("withholds cancellation checkpoint until aborted pipeline has released its writes", async () => {
    const drained = deferred<string[]>()
    const { core, persisted } = makeCore({ execute: () => drained.promise })
    await core.applyCommand(record({ type: "enqueue", tasks: [{ sourcePath: "raw/sources/a.txt" }] }))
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

  it("does not let the cancelled attempt overwrite a newly retried task", async () => {
    const drained = deferred<string[]>()
    const { core, execute } = makeCore({ execute: () => drained.promise })
    await core.applyCommand(record({ type: "enqueue", tasks: [{ sourcePath: "raw/sources/a.txt" }] }))
    await core.kick()
    const cancellation = core.applyCommand(record({ type: "cancelAll" }))
    await vi.waitFor(() => expect(core.snapshot().tasks[0].status).toBe("cancelled"))
    const id = core.snapshot().tasks[0].id
    await core.applyCommand(record({ type: "retry", taskIds: [id] }))
    drained.resolve(["wiki/a.md"])
    await cancellation
    await core.kick()
    await waitForStatus(core, "done")
    expect(execute).toHaveBeenCalledTimes(2)
  })

  it("retries at 3/6/12 seconds and stops after three retries", async () => {
    vi.useFakeTimers()
    const { core, execute } = makeCore({ execute: async () => { throw new Error("temporary") }, random: () => 0.5 })
    await core.applyCommand(record({ type: "enqueue", tasks: [{ sourcePath: "raw/sources/a.txt" }] }))
    await core.kick()
    await vi.advanceTimersByTimeAsync(0)
    for (const delay of [3_000, 6_000, 12_000]) await vi.advanceTimersByTimeAsync(delay)
    expect(execute).toHaveBeenCalledTimes(4)
    expect(core.snapshot().tasks[0]).toMatchObject({ status: "failed", retryCount: 3, error: "temporary" })
  })

  it("does not retry explicit nonretryable pipeline errors", async () => {
    const { core } = makeCore({ execute: async () => { throw Object.assign(new Error("bad input"), { nonRetryable: true }) } })
    await core.applyCommand(record({ type: "enqueue", tasks: [{ sourcePath: "raw/sources/a.txt" }] }))
    await core.kick()
    await waitForStatus(core, "failed")
    expect(core.snapshot().tasks[0].retryCount).toBe(0)
  })

  it("halts dispatch on persistence failure without acknowledging the command", async () => {
    const { core, execute } = makeCore({ persist: async () => { throw new Error("disk full") } })
    await expect(core.applyCommand(record({ type: "enqueue", tasks: [{ sourcePath: "raw/sources/a.txt" }] }))).rejects.toThrow("disk full")
    await core.kick()
    expect(execute).not.toHaveBeenCalled()
  })

  it("shutdown aborts all tasks and persists interrupted processing as pending", async () => {
    const { core, persisted } = makeCore({ execute: ({ signal }) => new Promise((resolve) => {
      signal.addEventListener("abort", () => resolve(["wiki/a.md"]), { once: true })
    }) })
    await core.applyCommand(record({ type: "enqueue", tasks: [{ sourcePath: "raw/sources/a.txt" }] }))
    await core.kick()
    await core.shutdown()
    expect(persisted[persisted.length - 1].tasks[0].status).toBe("pending")
  })

  it("computes bounded jitter around exponential retry delays", () => {
    expect(backoffDelayMs(1, () => 0)).toBe(1_500)
    expect(backoffDelayMs(2, () => 0.5)).toBe(6_000)
    expect(backoffDelayMs(3, () => 1)).toBe(18_000)
  })

  it("resumes legacy persisted cleanup intent and checkpoints completion before execution continues", async () => {
    const gate = deferred<string[]>()
    let cleanupRequired = false
    const { core, execute, persisted } = makeCore({ execute: async (execution) => {
      cleanupRequired = execution.task.needsCleanup === true
      if (cleanupRequired) await execution.onCleanupComplete()
      return gate.promise
    } })
    core.restore([{ id: "old", sourcePath: "raw/sources/a.txt", status: "pending", needsCleanup: true }])
    await core.kick()
    await vi.waitFor(() => expect(execute).toHaveBeenCalledTimes(1))
    expect(cleanupRequired).toBe(true)
    await vi.waitFor(() => expect(persisted[persisted.length - 1].tasks[0].needsCleanup).toBeUndefined())
    gate.resolve(["wiki/a.md"])
    await waitForStatus(core, "done")
  })
})
