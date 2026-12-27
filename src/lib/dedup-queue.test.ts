import { beforeEach, describe, expect, it, vi } from "vitest"
import type { QueueTask } from "./task-queue-core"
import type { DuplicateGroup } from "./dedup"

const view = vi.hoisted(() => {
  const listeners = new Set<(tasks: readonly QueueTask[]) => void>()
  const state = {
    projectId: "project-a" as string | null,
    tasks: [] as QueueTask[],
    send: vi.fn(async () => ({ commandId: "receipt-1" })),
    wait: vi.fn(async () => ({ tasks: state.tasks })),
    refresh: vi.fn(async () => {}),
    bump: vi.fn(),
  }
  const notify = () => {
    for (const listener of listeners) listener(state.tasks)
  }
  return {
    state,
    listeners,
    notify,
    attach: vi.fn(async (id: string) => {
      state.projectId = id
      await state.refresh()
    }),
    clear: vi.fn(() => {
      state.projectId = null
      state.tasks = []
      notify()
    }),
  }
})

vi.mock("./ingest-queue-commands", () => ({
  sendIngestCommand: view.state.send,
  fetchIngestResource: vi.fn(async () => ({ status: { workerOnline: true } })),
}))
vi.mock("./ingest-queue-view", () => ({
  attachQueueView: view.attach,
  clearQueueView: view.clear,
  getQueueSnapshot: () => ({ revision: 1, tasks: view.state.tasks }),
  getViewedProjectId: () => view.state.projectId,
  getIngestWorkerStatus: () => ({ workerOnline: true }),
  refreshQueueView: view.state.refresh,
  subscribeQueueSnapshot: (listener: (tasks: readonly QueueTask[]) => void) => {
    view.listeners.add(listener)
    listener(view.state.tasks)
    return () => { view.listeners.delete(listener) }
  },
  waitForIngestCommand: view.state.wait,
}))
vi.mock("@/stores/wiki-store", () => ({
  useWikiStore: { getState: () => ({ bumpDataVersion: view.state.bump }) },
}))

import {
  enqueueMerge,
  cancelTask,
  retryTask,
  clearQueueState,
  getQueue,
  getQueueSummary,
  pauseQueue,
  restoreQueue,
  resumeProcessing,
  groupKey,
} from "./dedup-queue"

const TEST_ID = "project-a"
const TEST_PATH = "/project-a"
const TEST_ID_B = "project-b"
const TEST_PATH_B = "/project-b"

function makeGroup(slugs: string[]): DuplicateGroup {
  return { slugs, confidence: "high", reason: "test" }
}

function dedupTask(
  id: string,
  status: QueueTask["status"] = "pending",
  extra: Partial<QueueTask> = {},
): QueueTask {
  return {
    id,
    projectId: TEST_ID,
    kind: "dedup-merge",
    payload: { group: makeGroup(["a", "b"]), canonicalSlug: "a" },
    status,
    addedAt: 1,
    error: null,
    retryCount: 0,
    ...extra,
  }
}

function emit(tasks: QueueTask[]) {
  view.state.tasks = tasks
  view.notify()
}

beforeEach(async () => {
  clearQueueState()
  view.state.tasks = []
  view.state.projectId = "project-a"
  vi.clearAllMocks()
  view.state.send.mockResolvedValue({ commandId: "receipt-1" })
  await restoreQueue(TEST_ID, TEST_PATH)
})

describe("dedup-queue facade", () => {
  it("enqueues a dedup-merge task through the durable command endpoint", async () => {
    const emitTask = dedupTask("dedup-new")
    view.state.wait.mockImplementationOnce(async () => {
      emit([emitTask])
      return { tasks: view.state.tasks }
    })
    const id = await enqueueMerge(TEST_ID, makeGroup(["a", "b"]), "a")
    expect(id).toMatch(/^dedup-/)
    expect(view.state.send).toHaveBeenCalledWith(TEST_ID, {
      type: "enqueue",
      tasks: [{
        id,
        kind: "dedup-merge",
        payload: { group: makeGroup(["a", "b"]), canonicalSlug: "a" },
      }],
    })
    expect(view.state.wait).toHaveBeenCalledWith(TEST_ID, "receipt-1")
    expect(getQueue()).toMatchObject([{ id: "dedup-new", canonicalSlug: "a", status: "pending" }])
  })

  it("reuses the same task id for the same slug-set in any order", async () => {
    view.state.wait.mockResolvedValue({ tasks: [] })
    const existing = dedupTask("dedup-existing")
    emit([existing])
    const id = await enqueueMerge(TEST_ID, makeGroup(["b", "a"]), "b")
    expect(id).toBe("dedup-existing")
    expect(view.state.send).toHaveBeenCalledWith(TEST_ID, {
      type: "enqueue",
      tasks: [{ id: "dedup-existing", kind: "dedup-merge", payload: { group: makeGroup(["b", "a"]), canonicalSlug: "b" } }],
    })
  })

  it("requires the currently restored project for enqueue", async () => {
    await expect(enqueueMerge(TEST_ID_B, makeGroup(["a", "b"]), "a")).rejects.toThrow("not the active project")
    expect(view.state.send).not.toHaveBeenCalled()
  })

  it("forgets done and cancelled rows in the projected queue", () => {
    emit([
      dedupTask("pending", "pending"),
      dedupTask("processing", "processing"),
      dedupTask("failed", "failed", { error: "boom", retryCount: 3 }),
      dedupTask("done", "done"),
      dedupTask("cancelled", "cancelled"),
      {
        id: "ingest-1",
        projectId: TEST_ID,
        kind: "ingest",
        payload: { sourcePath: "raw/sources/a.md", folderContext: "" },
        status: "pending",
        addedAt: 2,
        error: null,
        retryCount: 0,
      },
    ])
    expect(getQueue().map((task) => task.id)).toEqual(["pending", "processing", "failed"])
    expect(getQueueSummary()).toMatchObject({
      pending: 1, processing: 1, failed: 1, total: 3, restoredBacklogWaiting: false,
    })
  })

  it("restored pending dedup backlog waits as held until resumeProcessing releases it", async () => {
    emit([dedupTask("restored", "pending", { held: true })])
    expect(getQueueSummary().restoredBacklogWaiting).toBe(true)
    resumeProcessing()
    await vi.waitFor(() => expect(view.state.send).toHaveBeenCalledWith(TEST_ID, { type: "clearHeld" }))
    emit([dedupTask("restored", "pending")])
    expect(getQueueSummary().restoredBacklogWaiting).toBe(false)
  })

  it("cancelTask sends cancel and waits for the worker barrier; cancelled rows leave the view", async () => {
    emit([dedupTask("task-1", "processing")])
    const cancellation = cancelTask("task-1")
    await vi.waitFor(() => expect(view.state.send).toHaveBeenCalledWith(TEST_ID, { type: "cancel", taskIds: ["task-1"] }))
    emit([dedupTask("task-1", "cancelled")])
    await cancellation
    expect(view.state.wait).toHaveBeenCalledWith(TEST_ID, "receipt-1")
    expect(getQueue()).toHaveLength(0)
  })

  it("retryTask sends a retry command for known dedup tasks only", async () => {
    emit([dedupTask("task-1", "failed")])
    await retryTask("task-1")
    expect(view.state.send).toHaveBeenCalledWith(TEST_ID, { type: "retry", taskIds: ["task-1"] })
    view.state.send.mockClear()
    await retryTask("missing")
    expect(view.state.send).not.toHaveBeenCalled()
  })

  it("bumps the wiki data version when a dedup task transitions to done", () => {
    emit([dedupTask("task-1", "pending")])
    emit([dedupTask("task-1", "processing")])
    expect(view.state.bump).not.toHaveBeenCalled()
    emit([dedupTask("task-1", "done")])
    expect(view.state.bump).toHaveBeenCalledTimes(1)
    emit([dedupTask("task-1", "done")])
    expect(view.state.bump).toHaveBeenCalledTimes(1)
  })

  it("detaches on pauseQueue and does not leak tasks across projects", async () => {
    emit([dedupTask("task-1", "pending")])
    await pauseQueue()
    expect(getQueue()).toHaveLength(0)
    expect(view.clear).toHaveBeenCalled()
    await restoreQueue(TEST_ID_B, TEST_PATH_B)
    expect(view.attach).toHaveBeenLastCalledWith(TEST_ID_B)
    expect(getQueueSummary().total).toBe(0)
  })

  it("re-exports the shared group key", () => {
    expect(groupKey(["B", "a"])).toBe("a,b")
  })
})
