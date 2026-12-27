import { beforeEach, describe, expect, it, vi } from "vitest"
import type { WikiState } from "@/stores/wiki-store"
import type { TaskExecution } from "../task-queue-core"

const mocks = vi.hoisted(() => ({
  executeMerge: vi.fn(),
  acquire: vi.fn(),
  release: vi.fn(),
  check: vi.fn(),
}))

vi.mock("@/lib/dedup-merge-runner", () => ({ executeMerge: mocks.executeMerge }))
vi.mock("./lease", () => ({ acquireProjectLease: mocks.acquire }))

import { executeDedupMergeTask } from "./dedup-merge-task"

const state = {
  project: { id: "project-a", path: "/project-a" },
  llmConfig: { provider: "openai", apiKey: "k", model: "m" },
} as unknown as WikiState

const payload = {
  group: { slugs: ["a", "b"], confidence: "high", reason: "duplicate" },
  canonicalSlug: "a",
}

function execution(taskPayload: unknown, signal = new AbortController().signal) {
  const results: unknown[] = []
  const onResult = vi.fn(async (value: unknown) => { results.push(value) })
  const value: TaskExecution = {
    task: {
      id: "dedup-1",
      projectId: "project-a",
      kind: "dedup-merge",
      payload: taskPayload,
      status: "processing",
      addedAt: 1,
      error: null,
      retryCount: 0,
    },
    signal,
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
  mocks.executeMerge.mockResolvedValue({
    canonicalContent: "merged",
    canonicalPath: "wiki/entities/a.md",
    rewrites: [{ path: "wiki/index.md", newContent: "index" }],
    pagesToDelete: ["wiki/entities/b.md"],
    backup: [],
  })
})

describe("dedup-merge worker executor", () => {
  it("rejects malformed payloads before leasing the project", async () => {
    const { value } = execution({ group: { slugs: ["a"] }, canonicalSlug: "missing" })
    await expect(executeDedupMergeTask(value, state, emit)).rejects.toThrow("canonicalSlug")
    expect(mocks.acquire).not.toHaveBeenCalled()
    expect(mocks.executeMerge).not.toHaveBeenCalled()
  })

  it("runs executeMerge under a lease and publishes mergedInto/pages", async () => {
    let observedSignal: AbortSignal | undefined
    mocks.executeMerge.mockImplementation(async (
      _path: string,
      _group: unknown,
      _slug: string,
      _llm: unknown,
      options: { signal?: AbortSignal },
    ) => {
      observedSignal = options.signal
      return {
        canonicalContent: "merged",
        canonicalPath: "wiki/entities/a.md",
        rewrites: [{ path: "wiki/index.md", newContent: "index" }],
        pagesToDelete: ["wiki/entities/b.md"],
        backup: [],
      }
    })
    const { value, results } = execution(payload)
    const result = await executeDedupMergeTask(value, state, emit)

    expect(mocks.acquire).toHaveBeenCalledWith("project-a")
    expect(mocks.executeMerge).toHaveBeenCalledWith(
      "/project-a",
      payload.group,
      "a",
      state.llmConfig,
      { signal: expect.any(AbortSignal) },
    )
    expect(observedSignal?.aborted).toBe(false)
    expect(result).toEqual({
      mergedInto: "a",
      pages: ["wiki/entities/a.md", "wiki/index.md", "wiki/entities/b.md"],
    })
    expect(results).toEqual([result])
    expect(mocks.check).toHaveBeenCalled()
    expect(mocks.release).toHaveBeenCalledTimes(1)
  })

  it("propagates execution cancellation into executeMerge", async () => {
    const controller = new AbortController()
    let observedSignal: AbortSignal | undefined
    mocks.executeMerge.mockImplementation(async (
      _path: string,
      _group: unknown,
      _slug: string,
      _llm: unknown,
      options: { signal?: AbortSignal },
    ) => {
      observedSignal = options.signal
      if (!observedSignal?.aborted) {
        await new Promise<void>((resolve) => {
          observedSignal?.addEventListener("abort", () => resolve(), { once: true })
        })
      }
      throw new Error("merge cancelled")
    })
    const { value } = execution(payload, controller.signal)
    const pending = executeDedupMergeTask(value, state, emit)
    controller.abort()
    await expect(pending).rejects.toThrow("merge cancelled")
    expect(observedSignal?.aborted).toBe(true)
    expect(mocks.release).toHaveBeenCalledTimes(1)
  })

  it("surfaces lease-busy acquisition as transient", async () => {
    mocks.acquire.mockRejectedValueOnce(Object.assign(new Error("project is busy"), { transient: true }))
    const { value } = execution(payload)
    await expect(executeDedupMergeTask(value, state, emit)).rejects.toMatchObject({
      message: "project is busy",
      transient: true,
    })
  })

  it("propagates merge failures and releases the lease", async () => {
    mocks.executeMerge.mockRejectedValueOnce(new Error("merge failed"))
    const { value } = execution(payload)
    await expect(executeDedupMergeTask(value, state, emit)).rejects.toThrow("merge failed")
    expect(mocks.release).toHaveBeenCalledTimes(1)
  })
})
