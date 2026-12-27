import { beforeEach, describe, expect, it, vi } from "vitest"
import type { WikiState } from "@/stores/wiki-store"
import type { ReviewItem } from "@/stores/review-store"
import type { TaskExecution } from "../task-queue-core"
import type { ReviewRebuildOutcome } from "@/lib/review-rebuild"

const mocks = vi.hoisted(() => ({
  run: vi.fn(),
  acquire: vi.fn(),
  release: vi.fn(),
  check: vi.fn(),
  load: vi.fn(),
  save: vi.fn(),
  lock: vi.fn(async (_path: string, operation: () => Promise<unknown>) => operation()),
}))

vi.mock("@/lib/review-rebuild", async (importOriginal) => {
  const actual = await importOriginal<typeof import("@/lib/review-rebuild")>()
  return { ...actual, runReviewRebuild: mocks.run }
})
vi.mock("./lease", () => ({ acquireProjectLease: mocks.acquire }))
vi.mock("@/lib/project-mutex", () => ({ withProjectLock: mocks.lock }))
vi.mock("@/lib/persist", () => ({ loadReviewItems: mocks.load, saveReviewItems: mocks.save }))

import { executeReviewRebuildTask } from "./review-rebuild-task"

const state = {
  project: { id: "project-a", path: "/project-a" },
  llmConfig: { provider: "openai", apiKey: "k", model: "m" },
  generalConfig: { reviewRebuildConcurrency: 5 },
} as unknown as WikiState

const payload = {
  items: [
    { id: "one", type: "confirm", title: "One", description: "First" },
    { id: "two", type: "duplicate", title: "Two", description: "Second", affectedPages: ["a", "b"] },
  ],
}

function review(id: string, extra: Partial<ReviewItem> = {}): ReviewItem {
  return {
    id,
    type: "confirm",
    title: id,
    description: `Description ${id}`,
    options: [],
    resolved: false,
    createdAt: 1,
    ...extra,
  }
}

function outcome(extra: Partial<ReviewRebuildOutcome> = {}): ReviewRebuildOutcome {
  return {
    deletedIds: [],
    updates: [],
    failures: [],
    counts: { ruleDeleted: 0, llmDeleted: 0, updated: 0, kept: 2, unprocessed: 0 },
    llmSkipped: false,
    cancelled: false,
    ...extra,
  }
}

function execution(
  taskPayload: unknown,
  options: { signal?: AbortSignal; results?: unknown[] } = {},
) {
  const results = options.results ?? []
  const onResult = vi.fn(async (value: unknown) => { results.push(value) })
  const task = {
    id: "task-1",
    projectId: "project-a",
    kind: "review-rebuild" as const,
    payload: taskPayload,
    status: "processing" as const,
    addedAt: 1,
    error: null,
    retryCount: 0,
  }
  const value: TaskExecution = {
    task,
    signal: options.signal ?? new AbortController().signal,
    onResult,
    onCleanupComplete: vi.fn(async () => {}),
    runCommit: async (operation) => operation(),
  }
  return { value, onResult, results }
}

const emit = vi.fn()
let leaseController: AbortController

beforeEach(() => {
  vi.clearAllMocks()
  leaseController = new AbortController()
  mocks.acquire.mockResolvedValue({
    token: "lease-token",
    signal: leaseController.signal,
    check: mocks.check,
    release: mocks.release,
  })
  mocks.release.mockResolvedValue(undefined)
  mocks.load.mockResolvedValue([])
  mocks.save.mockResolvedValue(undefined)
  mocks.lock.mockImplementation(async (_path, operation) => operation())
  mocks.run.mockResolvedValue(outcome())
})

describe("review-rebuild worker executor", () => {
  it("rejects malformed payloads before leasing the project", async () => {
    const { value } = execution({ items: [] })
    await expect(executeReviewRebuildTask(value, state, emit)).rejects.toThrow("non-empty items")
    expect(mocks.acquire).not.toHaveBeenCalled()
    expect(mocks.run).not.toHaveBeenCalled()
  })

  it("streams rules/llm progress then a final result and writes matched ids back", async () => {
    const results: unknown[] = []
    mocks.load.mockResolvedValue([
      review("gone"),
      review("upd", { description: "old" }),
      review("resolved-gone", { resolved: true, resolvedAction: "kept" }),
      review("untouched"),
    ])
    mocks.run.mockImplementation(async (options: {
      items: unknown[]
      concurrency?: number
      onProgress?: (done: number, total: number) => void
    }) => {
      expect(options.items).toHaveLength(2)
      expect(options.concurrency).toBe(5)
      options.onProgress?.(1, 2)
      options.onProgress?.(2, 2)
      return outcome({
        deletedIds: ["gone", "resolved-gone", "missing-id"],
        updates: [{ id: "upd", description: "new description" }, { id: "missing-id", description: "x" }],
        counts: { ruleDeleted: 1, llmDeleted: 1, updated: 1, kept: 0, unprocessed: 0 },
      })
    })

    const { value } = execution(payload, { results })
    const result = await executeReviewRebuildTask(value, state, emit)

    expect(results).toEqual([
      { phase: "rules", done: 0, total: 2 },
      { phase: "llm", done: 1, total: 2 },
      { phase: "llm", done: 2, total: 2 },
      expect.objectContaining({
        phase: "done",
        done: 2,
        total: 2,
        cancelled: false,
        llmSkipped: false,
        counts: { ruleDeleted: 1, llmDeleted: 1, updated: 1, kept: 0, unprocessed: 0 },
      }),
    ])
    expect(result.counts).toMatchObject({ ruleDeleted: 1, llmDeleted: 1, updated: 1 })
    expect(mocks.save).toHaveBeenCalledWith("/project-a", [
      review("upd", { description: "new description" }),
      review("resolved-gone", { resolved: true, resolvedAction: "kept" }),
      review("untouched"),
    ])
    expect(mocks.check).toHaveBeenCalled()
    expect(mocks.release).toHaveBeenCalledTimes(1)
  })

  it("keeps failed items and skips writing when nothing changed", async () => {
    mocks.load.mockResolvedValue([review("failure")])
    mocks.run.mockResolvedValue(outcome({
      failures: [{ id: "failure", title: "Failure", type: "confirm", error: "bad json" }],
      counts: { ruleDeleted: 0, llmDeleted: 0, updated: 0, kept: 0, unprocessed: 1 },
    }))
    const { value, results } = execution(payload)
    const result = await executeReviewRebuildTask(value, state, emit)
    expect(result.failures).toHaveLength(1)
    expect(mocks.save).not.toHaveBeenCalled()
    expect(results[results.length - 1]).toMatchObject({ phase: "done", failures: [{ id: "failure" }] })
  })

  it("writes partial results from a cancelled run", async () => {
    const controller = new AbortController()
    controller.abort()
    mocks.load.mockResolvedValue([review("a"), review("b")])
    mocks.run.mockResolvedValue(outcome({
      deletedIds: ["a"],
      counts: { ruleDeleted: 0, llmDeleted: 1, updated: 0, kept: 0, unprocessed: 1 },
      cancelled: true,
    }))
    const { value } = execution(payload, { signal: controller.signal })
    const result = await executeReviewRebuildTask(value, state, emit)
    expect(result.cancelled).toBe(true)
    expect(mocks.save).toHaveBeenCalledWith("/project-a", [review("b")])
  })

  it("propagates executor failures and releases the lease", async () => {
    mocks.run.mockRejectedValue(new Error("analysis exploded"))
    const { value } = execution(payload)
    await expect(executeReviewRebuildTask(value, state, emit)).rejects.toThrow("analysis exploded")
    expect(mocks.save).not.toHaveBeenCalled()
    expect(mocks.release).toHaveBeenCalledTimes(1)
  })

  it("surfaces lease-busy acquisition for the engine's transient retry", async () => {
    mocks.acquire.mockRejectedValueOnce(Object.assign(new Error("project is busy"), { transient: true }))
    const { value } = execution(payload)
    await expect(executeReviewRebuildTask(value, state, emit)).rejects.toMatchObject({
      message: "project is busy",
      transient: true,
    })
    expect(mocks.run).not.toHaveBeenCalled()
  })

  it("skips writeback when the lease is lost mid-run", async () => {
    mocks.run.mockResolvedValue(outcome({ deletedIds: ["a"] }))
    mocks.check.mockImplementationOnce(() => { throw Object.assign(new Error("lease lost"), { transient: true }) })
    const { value, results } = execution(payload)
    await expect(executeReviewRebuildTask(value, state, emit)).rejects.toThrow("lease lost")
    expect(mocks.save).not.toHaveBeenCalled()
    expect(results.some((entry) =>
      typeof entry === "object" && entry !== null && "phase" in entry && entry.phase === "done",
    )).toBe(false)
  })
})
