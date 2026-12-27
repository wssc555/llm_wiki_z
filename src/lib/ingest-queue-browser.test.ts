import { afterEach, beforeEach, describe, expect, it, vi } from "vitest"
import type { IngestTask } from "./ingest-queue"

const events = vi.hoisted(() => new Map<string, (event: { payload: Record<string, unknown> }) => void>())
vi.mock("./transport", () => ({
  listen: vi.fn(async (name: string, handler: (event: { payload: Record<string, unknown> }) => void) => {
    events.set(name, handler)
    return () => { events.delete(name) }
  }),
}))
vi.mock("./transport/runtime", () => ({ apiUrl: (path: string) => `/api/v1${path}`, authHeaders: () => ({}) }))

import {
  cancelAllTasks, clearQueueState, enqueueIngest, getQueue, getQueueSummary,
  pauseQueue, restoreQueue,
} from "./ingest-queue"
import { refreshQueueView } from "./ingest-queue-view"
import { sendIngestCommand } from "./ingest-queue-commands"
import { useTaskTraceStore } from "@/stores/task-trace-store"
import { createTrace } from "./task-trace"

function task(projectId = "project-a"): IngestTask {
  return {
    id: "task-1", projectId, kind: "ingest",
    payload: { sourcePath: "raw/sources/paper.md", folderContext: "" },
    sourcePath: "raw/sources/paper.md", folderContext: "",
    status: "processing", addedAt: 1, error: null, retryCount: 0,
  }
}

let tasks: IngestTask[]
let revision: number
let appliedCommandIds: string[]
let workerOnline: boolean
let cachedTraces: Record<string, unknown>[]
let requests: Array<{ url: string; init?: RequestInit }>

beforeEach(() => {
  tasks = [task()]
  revision = 1
  appliedCommandIds = []
  workerOnline = true
  cachedTraces = []
  requests = []
  events.clear()
  vi.stubGlobal("fetch", vi.fn(async (url: string, init?: RequestInit) => {
    requests.push({ url, init })
    if (url.endsWith("/commands")) return new Response(JSON.stringify({ ok: true, commandId: "command-1" }))
    if (url.endsWith("/status")) return new Response(JSON.stringify({ ok: true, status: { workerOnline } }))
    if (url.endsWith("/traces")) return new Response(JSON.stringify({ ok: true, traces: cachedTraces }))
    return new Response(JSON.stringify({ ok: true, queue: { revision, tasks, appliedCommandIds } }))
  }))
})

afterEach(() => {
  clearQueueState()
  vi.useRealTimers()
  vi.unstubAllGlobals()
})

describe("browser ingest command/view", () => {
  it("restores processing rows without running, rewriting, or resuming them", async () => {
    await restoreQueue("project-a", "/project-a")
    expect(getQueue()[0].status).toBe("processing")
    expect(requests.every(({ init }) => !init?.method)).toBe(true)
    expect([...events.keys()]).toEqual(["ingest://queue-updated", "ingest://status", "ingest://trace"])
  })

  it("detaches on project switch without sending a pause command", async () => {
    await restoreQueue("project-a", "/project-a")
    await pauseQueue()
    expect(getQueue()).toEqual([])
    expect(events.size).toBe(0)
    tasks = [task("project-b")]
    await restoreQueue("project-b", "/project-b")
    expect(getQueue()[0].projectId).toBe("project-b")
    expect(requests.some(({ init }) => init?.method === "POST")).toBe(false)
  })

  it("refreshes snapshots on an SSE revision gap and ignores other projects", async () => {
    await restoreQueue("project-a", "/project-a")
    tasks = [{ ...task(), status: "done" }]
    revision = 9
    events.get("ingest://queue-updated")!({ payload: { projectId: "project-b", revision: 9 } })
    expect(getQueue()[0].status).toBe("processing")
    events.get("ingest://queue-updated")!({ payload: { projectId: "project-a", revision: 9 } })
    await refreshQueueView()
    expect(getQueue()[0].status).toBe("done")
  })

  it("repairs a missed event with polling and exposes offline status", async () => {
    vi.useFakeTimers()
    await restoreQueue("project-a", "/project-a")
    tasks = []
    revision++
    workerOnline = false
    await vi.advanceTimersByTimeAsync(5_000)
    expect(getQueue()).toEqual([])
    expect(getQueueSummary().workerOnline).toBe(false)
  })

  it("retains live completed rows and traces when disk snapshots omit them", async () => {
    await restoreQueue("project-a", "/project-a")
    const trace = createTrace("task-1")
    events.get("ingest://trace")!({ payload: { projectId: "project-a", taskId: "task-1", trace } })
    tasks = []
    revision = 2
    events.get("ingest://queue-updated")!({ payload: {
      projectId: "project-a", queue: { revision, tasks: [{ ...task(), status: "done" }] },
    } })
    await refreshQueueView()
    expect(getQueue()[0].status).toBe("done")
    expect(useTaskTraceStore.getState().traces["task-1"]).toEqual(trace)
    revision++
    await refreshQueueView()
    expect(getQueue()[0].status).toBe("done")
    events.get("ingest://queue-updated")!({ payload: {
      projectId: "project-a", queue: { revision: ++revision, tasks: [] },
    } })
    await refreshQueueView()
    expect(getQueue()).toEqual([])
    expect(useTaskTraceStore.getState().traces["task-1"]).toBeUndefined()
  })

  it("rehydrates cached traces on attach so a refreshed processing task has steps", async () => {
    const trace = createTrace("task-1")
    cachedTraces = [{ projectId: "project-a", taskId: "task-1", trace }]
    await restoreQueue("project-a", "/project-a")
    expect(useTaskTraceStore.getState().traces["task-1"]).toEqual(trace)
    expect(requests.some(({ url }) => url.endsWith("/traces"))).toBe(true)
  })

  it("does not regress a live trace with a stale replay snapshot", async () => {
    const fresh = createTrace("task-1")
    const stale = createTrace("task-1")
    cachedTraces = [{ projectId: "project-a", taskId: "task-1", trace: stale }]
    await restoreQueue("project-a", "/project-a")
    events.get("ingest://trace")!({ payload: { projectId: "project-a", taskId: "task-1", trace: fresh } })
    expect(useTaskTraceStore.getState().traces["task-1"]).toEqual(fresh)
  })

  it("replays full trace snapshots only for the viewed project", async () => {
    await restoreQueue("project-a", "/project-a")
    const trace = createTrace("task-1")
    events.get("ingest://trace")!({ payload: { projectId: "project-b", taskId: "task-1", trace } })
    expect(useTaskTraceStore.getState().traces).toEqual({})
    events.get("ingest://trace")!({ payload: { projectId: "project-a", taskId: "task-1", trace } })
    expect(useTaskTraceStore.getState().traces["task-1"]).toEqual(trace)
  })

  it("accepts enqueue while offline using only the durable command endpoint", async () => {
    workerOnline = false
    await restoreQueue("project-a", "/project-a")
    const id = await enqueueIngest("project-a", "raw/sources/new.md")
    const writes = requests.filter(({ init }) => init?.method === "POST")
    expect(writes).toHaveLength(1)
    expect(JSON.parse(writes[0].init!.body as string)).toMatchObject({
      command: { type: "enqueue", tasks: [{ id, kind: "ingest", payload: { sourcePath: "raw/sources/new.md", folderContext: "" } }] },
      idempotencyKey: expect.any(String),
    })
    expect(id).not.toBe("command-1")
  })

  it("retries a lost command response with the same idempotency key", async () => {
    const fetchMock = vi.mocked(fetch)
    fetchMock.mockRejectedValueOnce(new TypeError("connection lost"))
    await sendIngestCommand("project-a", { type: "resume" })
    expect(fetchMock.mock.calls[0][1]?.body).toBe(fetchMock.mock.calls[1][1]?.body)
  })

  it("waits for the worker checkpoint before allowing destructive callers to continue", async () => {
    vi.useFakeTimers()
    await restoreQueue("project-a", "/project-a")
    let finished = false
    const cancellation = cancelAllTasks().then(() => { finished = true })
    await vi.advanceTimersByTimeAsync(0)
    expect(finished).toBe(false)
    tasks = [{ ...task(), status: "cancelled" }]
    revision++
    appliedCommandIds = ["command-1"]
    await vi.advanceTimersByTimeAsync(150)
    await cancellation
    expect(finished).toBe(true)
    expect(getQueue()[0].status).toBe("cancelled")
  })

  it("fails a destructive operation within a bounded interval when the worker is offline", async () => {
    vi.useFakeTimers()
    workerOnline = false
    await restoreQueue("project-a", "/project-a")
    const result = expect(cancelAllTasks()).rejects.toThrow("background work may still be active")
    await vi.advanceTimersByTimeAsync(30_100)
    await result
    expect(getQueue()[0].status).toBe("processing")
  })
})
