import { beforeEach, describe, expect, it, vi } from "vitest"
import type { WikiState } from "@/stores/wiki-store"
import type { QueueTask } from "../task-queue-core"
import type { ReviewItem } from "@/stores/review-store"

const mocks = vi.hoisted(() => ({
  acquire: vi.fn(), cleanup: vi.fn(), sweep: vi.fn(), load: vi.fn(), save: vi.fn(),
  check: vi.fn(), release: vi.fn(),
  lock: vi.fn(async (_path: string, operation: () => Promise<unknown>) => operation()),
}))
vi.mock("@/lib/ingest", () => ({ autoIngest: vi.fn() }))
vi.mock("@/lib/sweep-reviews", () => ({ sweepResolvedReviews: mocks.sweep }))
vi.mock("./lease", () => ({ acquireProjectLease: mocks.acquire }))
vi.mock("./source-cleanup", () => ({ cleanupSource: mocks.cleanup }))
vi.mock("./trace", () => ({ finishWorkerTrace: vi.fn() }))
vi.mock("@/lib/persist", () => ({ loadReviewItems: mocks.load, saveReviewItems: mocks.save }))
vi.mock("@/lib/project-mutex", () => ({ withProjectLock: mocks.lock }))

import { cleanupIngestSource, sweepIngestReviews } from "./pipeline"
import { currentPipeline } from "./context"
import { useReviewStore } from "./ui-effects"

const state = { project: { id: "project-a", path: "/project-a" } } as WikiState
const source: QueueTask = {
  id: "task", projectId: "project-a", kind: "ingest",
  payload: { sourcePath: "raw/sources/a.md", folderContext: "" },
  status: "done", addedAt: 1, error: null, retryCount: 0,
}
let leaseController: AbortController

beforeEach(() => {
  vi.resetAllMocks()
  leaseController = new AbortController()
  mocks.acquire.mockResolvedValue({ token: "project-lease", signal: leaseController.signal, check: mocks.check, release: mocks.release })
  mocks.release.mockResolvedValue(undefined)
  mocks.cleanup.mockResolvedValue(undefined)
  mocks.lock.mockImplementation(async (_path, operation) => operation())
  mocks.load.mockResolvedValue([])
  mocks.save.mockResolvedValue(undefined)
  mocks.sweep.mockResolvedValue(0)
})

describe("worker queue maintenance pipeline", () => {
  it("cleans only the source's derived data under its project lock and lease", async () => {
    const signal = new AbortController().signal
    await cleanupIngestSource(source, state, signal, vi.fn())
    expect(mocks.acquire).toHaveBeenCalledWith("project-a")
    expect(mocks.lock).toHaveBeenCalledWith("/project-a", expect.any(Function))
    expect(mocks.cleanup).toHaveBeenCalledWith("/project-a", "/project-a/raw/sources/a.md", true)
    expect(mocks.check).toHaveBeenCalledTimes(1)
    expect(mocks.release).toHaveBeenCalledTimes(1)
  })

  it("propagates cleanup failure and releases its lease", async () => {
    mocks.cleanup.mockRejectedValueOnce(new Error("derived cleanup failed"))
    await expect(cleanupIngestSource(source, state, new AbortController().signal, vi.fn())).rejects.toThrow("derived cleanup failed")
    expect(mocks.release).toHaveBeenCalledTimes(1)
  })

  it("runs the existing sweep against persisted project reviews and saves resolutions", async () => {
    const item: ReviewItem = {
      id: "old", type: "missing-page", title: "Page missing", description: "review", options: [], resolved: false, createdAt: 1,
    }
    mocks.load.mockResolvedValue([item])
    mocks.sweep.mockImplementation(async (path, signal) => {
      expect(path).toBe("/project-a")
      expect(signal.aborted).toBe(false)
      expect(currentPipeline()).toMatchObject({ leaseToken: "project-lease", state })
      const reviews = useReviewStore.getState()
      expect(reviews.items).toHaveLength(1)
      reviews.resolveItem(reviews.items[0].id, "auto-resolved")
      return 1
    })
    await sweepIngestReviews(state, new AbortController().signal, vi.fn())
    expect(mocks.load).toHaveBeenCalledWith("/project-a", { strict: true })
    expect(mocks.save).toHaveBeenCalledWith("/project-a", [expect.objectContaining({ resolved: true, resolvedAction: "auto-resolved" })])
    expect(mocks.release).toHaveBeenCalledTimes(1)
  })

  it("skips lease acquisition and token spending for an already aborted sweep", async () => {
    const controller = new AbortController()
    controller.abort()
    await expect(sweepIngestReviews(state, controller.signal, vi.fn())).rejects.toThrow("Ingest cancelled")
    expect(mocks.acquire).not.toHaveBeenCalled()
    expect(mocks.sweep).not.toHaveBeenCalled()
  })

  it.each(["queue", "lease"] as const)("propagates %s cancellation to sweep without saving stale resolutions", async (origin) => {
    const controller = new AbortController()
    mocks.sweep.mockImplementation(async (_path, signal) => {
      if (origin === "queue") controller.abort()
      else leaseController.abort()
      expect(signal.aborted).toBe(true)
      return 0
    })
    await sweepIngestReviews(state, controller.signal, vi.fn())
    expect(mocks.save).not.toHaveBeenCalled()
    expect(mocks.release).toHaveBeenCalledTimes(1)
  })
})
