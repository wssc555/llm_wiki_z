import { afterEach, describe, expect, it, vi } from "vitest"
import { IngestWorkerRuntime } from "./runtime"
import { configureWorkerClient, WorkerSessionExpired } from "./client"
import type { QueueSnapshot, TaskQueueCore } from "../task-queue-core"
import type { InboxCommandRecord, WorkerEvent } from "./protocol"
import { cleanupIngestSource, sweepIngestReviews } from "./pipeline"

vi.mock("./pipeline", () => ({ executeIngest: vi.fn(), cleanupIngestSource: vi.fn(async () => {}), sweepIngestReviews: vi.fn(async () => {}) }))
vi.mock("./source-cleanup", () => ({ cleanupSource: vi.fn() }))
vi.mock("./config", () => ({
  projectRuntimeState: (saved: Record<string, unknown>, project: unknown) => ({ project, llmConfig: saved.llmConfig }),
}))

const runtimes: IngestWorkerRuntime[] = []
afterEach(async () => {
  vi.useRealTimers()
  await Promise.all(runtimes.splice(0).map((runtime) => runtime.shutdown()))
})

function harness(failPersistence = false) {
  configureWorkerClient({ serverUrl: "http://localhost:9999", token: "token", instanceId: "worker", serverInstanceId: "server", generation: 1 })
  let records: InboxCommandRecord[] = []
  let shutdown = false
  const saved = new Map<string, QueueSnapshot>()
  const events: string[] = []
  const requestJson = vi.fn(async (path: string): Promise<unknown> => {
    if (path === "/ingest/config") return { state: { llmConfig: { provider: "openai", model: "test", apiKey: "test" } }, configRevision: 1, shutdown }
    if (path === "/projects") return { projects: [{ id: "a", path: process.cwd() }] }
    if (path.endsWith("/commands?offset=0")) return { records, nextOffset: records.length * 100 }
    if (path.endsWith("/scheduled-import/config")) return { config: { enabled: false, path: "", lastScan: null } }
    throw new Error(`Unexpected GET ${path}`)
  })
  const postJson = vi.fn(async (path: string, _body?: unknown): Promise<unknown> => {
    if (path.endsWith("/commands/ack")) { events.push("ack"); records = [] }
    return {}
  })
  const execute = vi.fn(async () => ["wiki/test.md"])
  const runtime = new IngestWorkerRuntime({
    requestJson: requestJson as never, postJson: postJson as never, execute,
    readSnapshot: (async (path: string) => ({ value: saved.get(path) ?? null })) as never,
    writeSnapshot: async (path, snapshot) => {
      if (failPersistence) throw new Error("disk full")
      if (path.endsWith("ingest-queue.json")) { saved.set(path, structuredClone(snapshot) as QueueSnapshot); events.push("persist") }
    },
    logError: vi.fn(),
  })
  runtimes.push(runtime)
  return {
    runtime, saved, events, execute, postJson, requestJson,
    enqueue() {
      records.push({
        commandId: "once",
        idempotencyKey: "once",
        ts: 1,
        command: { type: "enqueue", tasks: [{ kind: "ingest", payload: { sourcePath: "raw/sources/test.txt", folderContext: "" } }] },
      })
    },
    stopAtServer() { shutdown = true },
  }
}

describe("ingest worker lifecycle", () => {
  it("wires successful drain sweeps and done-source cleanup to the project pipeline", async () => {
    const h = harness()
    vi.mocked(sweepIngestReviews).mockClear()
    vi.mocked(cleanupIngestSource).mockClear()
    h.enqueue()
    await h.runtime.tick()
    await vi.waitFor(() => expect(sweepIngestReviews).toHaveBeenCalledTimes(1))
    expect(sweepIngestReviews).toHaveBeenCalledWith(
      expect.objectContaining({ project: expect.objectContaining({ id: "a" }) }), expect.any(AbortSignal), expect.any(Function),
    )
    const core = (h.runtime as unknown as { projects: Map<string, { core: TaskQueueCore }> }).projects.get("a")!.core
    const taskId = core.snapshot().tasks[0].id
    await core.applyCommand({ commandId: "rerun", idempotencyKey: "rerun", ts: 2, command: { type: "reingest", taskId } })
    expect(cleanupIngestSource).toHaveBeenCalledWith(
      expect.objectContaining({ id: taskId, status: "done" }),
      expect.objectContaining({ project: expect.objectContaining({ id: "a" }) }), expect.any(AbortSignal), expect.any(Function),
    )
  })
  it("checkpoints command receipts before compacting the inbox", async () => {
    const h = harness()
    h.enqueue()
    await h.runtime.tick()
    expect(h.events.indexOf("persist")).toBeLessThan(h.events.indexOf("ack"))
    expect([...h.saved.values()][0].appliedCommandIds).toContain("once")
    await vi.waitFor(() => expect(h.execute).toHaveBeenCalledTimes(1))
    await h.runtime.tick()
    expect(h.execute).toHaveBeenCalledTimes(1)
  })

  it("coalesces simultaneous ticks", async () => {
    const h = harness()
    await Promise.all([h.runtime.tick(), h.runtime.tick(), h.runtime.tick()])
    expect(h.requestJson.mock.calls.filter(([path]) => path === "/projects")).toHaveLength(1)
  })

  it("batches trace updates for the same task for 200ms", async () => {
    const h = harness()
    vi.useFakeTimers()
    const emit = (h.runtime as unknown as { emit(event: WorkerEvent): void }).emit
    emit({ name: "ingest://trace", payload: { projectId: "a", taskId: "task", trace: { revision: 1 } } })
    emit({ name: "ingest://trace", payload: { projectId: "a", taskId: "task", trace: { revision: 2 } } })

    await vi.advanceTimersByTimeAsync(199)
    expect(h.postJson).not.toHaveBeenCalled()
    await vi.advanceTimersByTimeAsync(1)

    const traceCalls = h.postJson.mock.calls.filter(([path]) => path === "/ingest/worker-events")
    expect(traceCalls).toHaveLength(1)
    expect((traceCalls[0][1] as WorkerEvent).payload.trace).toEqual({ revision: 2 })
    vi.useRealTimers()
  })

  it("stops dispatch when the server requests shutdown", async () => {
    const h = harness()
    h.enqueue()
    h.stopAtServer()
    await h.runtime.run(1)
    expect(h.execute).not.toHaveBeenCalled()
    expect(h.requestJson.mock.calls.map(([path]) => path)).not.toContain("/projects")
  })

  it("exits immediately on worker session rejection", async () => {
    const h = harness()
    h.requestJson.mockRejectedValue(new WorkerSessionExpired("superseded"))
    await expect(h.runtime.run(1)).rejects.toThrow("superseded")
    expect(h.execute).not.toHaveBeenCalled()
  })

  it("keeps polling and heartbeating while a pause receipt waits for an active run", async () => {
    const h = harness()
    h.execute.mockImplementationOnce(() => new Promise<string[]>((resolve) => {
      h.requestJson.mockImplementation(async (path: string) => {
        if (path === "/ingest/config") return { state: {}, configRevision: 1 }
        if (path === "/projects") return { projects: [{ id: "a", path: process.cwd() }] }
        if (path.endsWith("/commands?offset=0")) return { records: [
          { commandId: "pause", idempotencyKey: "pause", ts: 2, command: { type: "pause" } },
          { commandId: "cancel", idempotencyKey: "cancel", ts: 3, command: { type: "cancelAll" } },
        ], nextOffset: 200 }
        return { config: { enabled: false } }
      })
      // The test resolves the simulated pipeline only after proving another tick runs.
      finish = resolve
    }))
    let finish!: (files: string[]) => void
    h.enqueue()
    await h.runtime.tick()
    await vi.waitFor(() => expect(finish).toBeTypeOf("function"))
    await h.runtime.tick()
    await h.runtime.tick()
    expect(h.postJson.mock.calls.filter(([path]) => path === "/ingest/worker/heartbeat").length).toBeGreaterThanOrEqual(3)
    finish(["wiki/test.md"])
  })

  it("does not acknowledge commands when snapshot persistence fails", async () => {
    const h = harness(true)
    h.enqueue()
    await h.runtime.tick()
    expect(h.postJson.mock.calls.some(([path]) => path.endsWith("/commands/ack"))).toBe(false)
    expect(h.execute).not.toHaveBeenCalled()
    // A failed durable queue is terminal for this process; shutdown surfaces it.
    await expect(h.runtime.shutdown()).rejects.toThrow("disk full")
    runtimes.splice(runtimes.indexOf(h.runtime), 1)
  })
})
