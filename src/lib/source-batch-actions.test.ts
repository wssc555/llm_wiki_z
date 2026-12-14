import { describe, expect, it, vi } from "vitest"
import {
  batchIngestTargets,
  emptyBatchIngestPlan,
  planBatchIngest,
} from "@/lib/source-batch-ingest"
import { runBatchIngestFlow, runReingestTaskFlow, runRemoveSourcesFlow } from "@/lib/source-batch-actions"

function batchMocks() {
  return {
    confirmOverwrite: vi.fn(async () => true),
    cancelQueued: vi.fn(async () => undefined),
    deleteDerived: vi.fn(async () => undefined),
    enqueue: vi.fn(async (paths: readonly string[]) => [...paths]),
  }
}

describe("runBatchIngestFlow — overwrite split (design §5.2)", () => {
  it("confirms, then cancels queued → deletes derived for R only → enqueues P ∪ R", async () => {
    const plan = planBatchIngest({
      selectedPaths: ["/p/fresh.md", "/p/old.md"],
      statuses: new Map([["/p/old.md", "ingested"]]),
      isIngestable: () => true,
    })
    const deps = batchMocks()
    deps.enqueue.mockResolvedValue(["task-1", "task-2"])

    const outcome = await runBatchIngestFlow(plan, [...plan.toIngest, ...plan.toOverwrite], deps)

    expect(deps.confirmOverwrite).toHaveBeenCalledWith(1, 2)
    // Call order: confirm → cancel → delete → enqueue.
    const order = [
      deps.confirmOverwrite.mock.invocationCallOrder[0],
      deps.cancelQueued.mock.invocationCallOrder[0],
      deps.deleteDerived.mock.invocationCallOrder[0],
      deps.enqueue.mock.invocationCallOrder[0],
    ]
    expect(order).toEqual([...order].sort((a, b) => a - b))
    // cancelQueued covers P ∪ R, deleteDerived only R.
    expect(deps.cancelQueued).toHaveBeenCalledWith(["/p/fresh.md", "/p/old.md"])
    expect(deps.deleteDerived).toHaveBeenCalledWith(["/p/old.md"])
    expect(deps.enqueue).toHaveBeenCalledWith(["/p/fresh.md", "/p/old.md"])

    expect(outcome).toEqual({ confirmed: true, queued: 2, overwritten: 1, skipped: 0 })
  })

  it("declining the overwrite confirmation aborts the whole batch — P is not queued", async () => {
    const plan = planBatchIngest({
      selectedPaths: ["/p/fresh.md", "/p/old.md"],
      statuses: new Map([["/p/old.md", "ingested"]]),
      isIngestable: () => true,
    })
    const deps = batchMocks()
    deps.confirmOverwrite.mockResolvedValue(false)

    const outcome = await runBatchIngestFlow(plan, [...plan.toIngest, ...plan.toOverwrite], deps)

    expect(deps.cancelQueued).not.toHaveBeenCalled()
    expect(deps.deleteDerived).not.toHaveBeenCalled()
    expect(deps.enqueue).not.toHaveBeenCalled()
    expect(outcome).toEqual({ confirmed: false, queued: 0, overwritten: 0, skipped: 0 })
  })

  it("pure first-time selection skips the confirmation and the derived-data wipe", async () => {
    const plan = planBatchIngest({
      selectedPaths: ["/p/a.md", "/p/b.md"],
      statuses: new Map(),
      isIngestable: () => true,
    })
    const deps = batchMocks()
    deps.enqueue.mockResolvedValue(["t1"])

    const outcome = await runBatchIngestFlow(plan, [...plan.toIngest, ...plan.toOverwrite], deps)

    expect(deps.confirmOverwrite).not.toHaveBeenCalled()
    expect(deps.deleteDerived).not.toHaveBeenCalled()
    expect(deps.cancelQueued).toHaveBeenCalledWith(["/p/a.md", "/p/b.md"])
    expect(deps.enqueue).toHaveBeenCalledWith(["/p/a.md", "/p/b.md"])
    expect(outcome).toEqual({ confirmed: true, queued: 1, overwritten: 0, skipped: 1 })
  })

  it("counts targets the enqueue layer dropped (e.g. no usable LLM) as skipped", async () => {
    const plan = planBatchIngest({
      selectedPaths: ["/p/a.md", "/p/b.md"],
      statuses: new Map(),
      isIngestable: () => true,
    })
    const deps = batchMocks()
    deps.enqueue.mockResolvedValue([])

    const outcome = await runBatchIngestFlow(plan, batchIngestTargets(plan), deps)

    expect(outcome).toEqual({ confirmed: true, queued: 0, overwritten: 0, skipped: 2 })
  })

  it("returns without any side effect when the plan has nothing to do", async () => {
    const deps = batchMocks()
    const outcome = await runBatchIngestFlow(emptyBatchIngestPlan(), [], deps)

    expect(deps.confirmOverwrite).not.toHaveBeenCalled()
    expect(deps.cancelQueued).not.toHaveBeenCalled()
    expect(deps.deleteDerived).not.toHaveBeenCalled()
    expect(deps.enqueue).not.toHaveBeenCalled()
    expect(outcome).toEqual({ confirmed: false, queued: 0, overwritten: 0, skipped: 0 })
  })
})

describe("runRemoveSourcesFlow — remove, keep files (design §5.3)", () => {
  function removeMocks() {
    return {
      confirmRemove: vi.fn(async () => true),
      cancelQueued: vi.fn(async () => undefined),
      deleteDerived: vi.fn(async () => undefined),
      persistRemoval: vi.fn(async () => undefined),
    }
  }

  it("confirms, then cancel queued → clean derived → persist removal, in order", async () => {
    const deps = removeMocks()

    const result = await runRemoveSourcesFlow(["/p/a.md", "/p/sub/b.md"], deps)

    expect(deps.confirmRemove).toHaveBeenCalledTimes(1)
    const order = [
      deps.confirmRemove.mock.invocationCallOrder[0],
      deps.cancelQueued.mock.invocationCallOrder[0],
      deps.deleteDerived.mock.invocationCallOrder[0],
      deps.persistRemoval.mock.invocationCallOrder[0],
    ]
    expect(order).toEqual([...order].sort((a, b) => a - b))
    expect(deps.cancelQueued).toHaveBeenCalledWith(["/p/a.md", "/p/sub/b.md"])
    expect(deps.deleteDerived).toHaveBeenCalledWith(["/p/a.md", "/p/sub/b.md"])
    expect(deps.persistRemoval).toHaveBeenCalledWith(["/p/a.md", "/p/sub/b.md"])
    expect(result).toEqual({ confirmed: true, removed: ["/p/a.md", "/p/sub/b.md"] })
  })

  it("declining leaves everything untouched", async () => {
    const deps = removeMocks()
    deps.confirmRemove.mockResolvedValue(false)

    const result = await runRemoveSourcesFlow(["/p/a.md"], deps)

    expect(deps.cancelQueued).not.toHaveBeenCalled()
    expect(deps.deleteDerived).not.toHaveBeenCalled()
    expect(deps.persistRemoval).not.toHaveBeenCalled()
    expect(result).toEqual({ confirmed: false, removed: [] })
  })

  it("an empty selection never asks for confirmation", async () => {
    const deps = removeMocks()

    const result = await runRemoveSourcesFlow([], deps)

    expect(deps.confirmRemove).not.toHaveBeenCalled()
    expect(result).toEqual({ confirmed: false, removed: [] })
  })
})

describe("runReingestTaskFlow — dock rerun of a done task (design §需求 3)", () => {
  function reingestMocks() {
    return {
      deleteDerived: vi.fn(async () => undefined),
      requeue: vi.fn(async () => undefined),
    }
  }

  it("wipes the derived data before requeueing, so the fresh run can't read it", async () => {
    const deps = reingestMocks()

    await runReingestTaskFlow(["/p/raw/sources/a.md"], deps)

    expect(deps.deleteDerived).toHaveBeenCalledWith(["/p/raw/sources/a.md"])
    expect(deps.requeue).toHaveBeenCalledWith(["/p/raw/sources/a.md"])
    expect(deps.deleteDerived.mock.invocationCallOrder[0])
      .toBeLessThan(deps.requeue.mock.invocationCallOrder[0])
  })

  it("does nothing for an empty path list", async () => {
    const deps = reingestMocks()

    await runReingestTaskFlow([], deps)

    expect(deps.deleteDerived).not.toHaveBeenCalled()
    expect(deps.requeue).not.toHaveBeenCalled()
  })
})
