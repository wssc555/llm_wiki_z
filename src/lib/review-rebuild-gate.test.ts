import { afterEach, beforeEach, describe, expect, it, vi } from "vitest"
import type { IngestTask } from "@/lib/ingest-queue"
import type { ReviewItem } from "@/stores/review-store"

const mocks = vi.hoisted(() => {
  const state = {
    tasks: [] as IngestTask[],
    listeners: new Set<(tasks: readonly IngestTask[]) => void>(),
    suspend: vi.fn(),
    resume: vi.fn(),
    loadReview: vi.fn(async () => [] as ReviewItem[]),
    saveReview: vi.fn(async () => {}),
  }
  const emit = (tasks: IngestTask[]) => {
    state.tasks = tasks
    for (const listener of state.listeners) listener([...tasks])
  }
  return { state, emit }
})

vi.mock("@/lib/ingest-queue", () => ({
  subscribeIngestQueue: (listener: (tasks: readonly IngestTask[]) => void) => {
    mocks.state.listeners.add(listener)
    listener(mocks.state.tasks)
    return () => { mocks.state.listeners.delete(listener) }
  },
}))
vi.mock("@/lib/auto-save", () => ({
  suspendAutoSave: mocks.state.suspend,
  resumeReviewAutoSave: mocks.state.resume,
}))
vi.mock("@/lib/persist", () => ({
  loadReviewItems: mocks.state.loadReview,
  saveReviewItems: mocks.state.saveReview,
}))

import { createReviewRebuildGate, type ReviewRebuildGate } from "./review-rebuild-gate"
import { normalizeReviewItems, useReviewStore } from "@/stores/review-store"
import { useWikiStore } from "@/stores/wiki-store"

let gate: ReviewRebuildGate | null = null

function rebuildTask(status: IngestTask["status"], result?: unknown): IngestTask {
  return {
    id: "rebuild-1",
    projectId: "project-a",
    kind: "review-rebuild",
    payload: { items: [{ id: "review-1", type: "confirm", title: "Check", description: "Desc" }] },
    result,
    sourcePath: "",
    folderContext: "",
    status,
    addedAt: 1,
    error: null,
    retryCount: 0,
  }
}

function reviewItem(id: string): ReviewItem {
  return {
    id,
    type: "confirm",
    title: `T-${id}`,
    description: `D-${id}`,
    options: [],
    resolved: false,
    createdAt: 1,
  }
}

const doneResult = {
  phase: "done",
  done: 2,
  total: 2,
  counts: { ruleDeleted: 1, llmDeleted: 0, updated: 1, kept: 0, unprocessed: 0 },
  failures: [],
  llmSkipped: false,
  cancelled: false,
}

beforeEach(() => {
  vi.useFakeTimers()
  mocks.state.tasks = []
  mocks.state.listeners.clear()
  mocks.state.suspend.mockClear()
  mocks.state.resume.mockClear()
  mocks.state.loadReview.mockClear().mockResolvedValue([])
  mocks.state.saveReview.mockClear().mockResolvedValue(undefined)
  useReviewStore.setState({ items: [] })
  useWikiStore.setState({
    project: { id: "project-a", name: "Project", path: "/project-a" } as never,
  })
})

afterEach(() => {
  gate?.dispose()
  gate = null
  vi.useRealTimers()
})

function setup(): void {
  gate = createReviewRebuildGate()
}

async function flushMicrotasks(): Promise<void> {
  await Promise.resolve()
  await Promise.resolve()
}

describe("review-rebuild gate", () => {
  it("suspends auto-save for the task lifetime and flushes the store first", async () => {
    useReviewStore.setState({ items: [reviewItem("review-1")] })
    setup()

    mocks.emit([rebuildTask("pending")])
    await flushMicrotasks()

    expect(mocks.state.suspend).toHaveBeenCalledTimes(1)
    expect(mocks.state.saveReview).toHaveBeenCalledWith("/project-a", [reviewItem("review-1")])
    expect(mocks.state.resume).not.toHaveBeenCalled()
  })

  it("reloads disk state before resuming auto-save on a terminal result", async () => {
    setup()
    mocks.emit([rebuildTask("processing")])
    await flushMicrotasks()

    const loaded = [reviewItem("review-2")]
    let release!: (value: ReviewItem[] | PromiseLike<ReviewItem[]>) => void
    const blocked = new Promise<ReviewItem[]>((resolve) => { release = resolve })
    mocks.state.loadReview.mockImplementationOnce(() => blocked)

    mocks.emit([rebuildTask("done", doneResult)])
    await flushMicrotasks()
    // Reload is in flight: auto-save must stay suspended.
    expect(mocks.state.loadReview).toHaveBeenCalledWith("/project-a")
    expect(mocks.state.resume).not.toHaveBeenCalled()

    release(loaded)
    await flushMicrotasks()

    // setItems remaps ids to their content-stable form on load.
    expect(useReviewStore.getState().items).toEqual(normalizeReviewItems(loaded))
    expect(mocks.state.resume).toHaveBeenCalledTimes(1)
  })

  it("keeps auto-save suspended when a retry re-arms the task during the reload", async () => {
    setup()
    mocks.emit([rebuildTask("processing")])
    await flushMicrotasks()

    let release!: (value: ReviewItem[] | PromiseLike<ReviewItem[]>) => void
    const blocked = new Promise<ReviewItem[]>((resolve) => { release = resolve })
    mocks.state.loadReview.mockImplementationOnce(() => blocked)

    mocks.emit([rebuildTask("failed", undefined)])
    mocks.emit([rebuildTask("pending")]) // retry while the reload is in flight
    await flushMicrotasks()
    release([])
    await flushMicrotasks()

    expect(mocks.state.resume).not.toHaveBeenCalled()
    expect(mocks.state.suspend).toHaveBeenCalledTimes(1)

    mocks.emit([rebuildTask("done", doneResult)])
    await vi.runAllTimersAsync()
    expect(mocks.state.resume).toHaveBeenCalledTimes(1)
  })

  it("waits for the counts result of a cancelled task before resuming", async () => {
    setup()
    mocks.emit([rebuildTask("processing")])
    await flushMicrotasks()

    // Cancel publishes before the executor's final onResult lands.
    mocks.emit([rebuildTask("cancelled", { phase: "llm", done: 1, total: 2 })])
    await flushMicrotasks()
    expect(mocks.state.resume).not.toHaveBeenCalled()
    expect(mocks.state.loadReview).not.toHaveBeenCalled()

    // The result arrives within the grace window: proceed immediately.
    mocks.emit([rebuildTask("cancelled", doneResult)])
    await flushMicrotasks()

    expect(mocks.state.loadReview).toHaveBeenCalledWith("/project-a")
    expect(mocks.state.resume).toHaveBeenCalledTimes(1)
  })

  it("treats a result-less cancelled task as terminal after the grace period", async () => {
    setup()
    mocks.emit([rebuildTask("processing")])
    await flushMicrotasks()

    mocks.emit([rebuildTask("cancelled", { phase: "llm", done: 0, total: 1 })])
    await flushMicrotasks()
    expect(mocks.state.resume).not.toHaveBeenCalled()

    await vi.advanceTimersByTimeAsync(30_000)

    expect(mocks.state.loadReview).toHaveBeenCalledWith("/project-a")
    expect(mocks.state.resume).toHaveBeenCalledTimes(1)
  })

  it("abandons the grace when a retry re-arms the task", async () => {
    setup()
    mocks.emit([rebuildTask("processing")])
    await flushMicrotasks()

    mocks.emit([rebuildTask("cancelled", { phase: "llm", done: 0, total: 1 })])
    await flushMicrotasks()
    mocks.emit([rebuildTask("pending")]) // retried during the grace window
    await flushMicrotasks()

    await vi.advanceTimersByTimeAsync(30_000)
    expect(mocks.state.resume).not.toHaveBeenCalled()

    mocks.emit([rebuildTask("done", doneResult)])
    await flushMicrotasks()
    expect(mocks.state.resume).toHaveBeenCalledTimes(1)
  })

  it("resumes without reloading when the user switches projects mid-rebuild", async () => {
    setup()
    mocks.emit([rebuildTask("processing")])
    await flushMicrotasks()
    expect(mocks.state.suspend).toHaveBeenCalledTimes(1)

    useWikiStore.setState({
      project: { id: "project-b", name: "Other", path: "/project-b" } as never,
    })
    await flushMicrotasks()

    expect(mocks.state.resume).toHaveBeenCalledTimes(1)
    expect(mocks.state.loadReview).not.toHaveBeenCalled()

    // Switching back with the rebuild still running suspends again: the
    // re-attached view refreshes the snapshot once the project is current.
    useWikiStore.setState({
      project: { id: "project-a", name: "Project", path: "/project-a" } as never,
    })
    mocks.emit([rebuildTask("processing")])
    await flushMicrotasks()
    expect(mocks.state.suspend).toHaveBeenCalledTimes(2)
  })

  it("does not write the old project's list into a switched store", async () => {
    setup()
    mocks.emit([rebuildTask("processing")])
    await flushMicrotasks()

    useWikiStore.setState({
      project: { id: "project-b", name: "Other", path: "/project-b" } as never,
    })
    await flushMicrotasks()

    // Terminal arrives after the switch: the gate skips the reload entirely.
    mocks.emit([rebuildTask("done", doneResult)])
    await flushMicrotasks()

    expect(mocks.state.loadReview).not.toHaveBeenCalled()
    expect(mocks.state.resume).toHaveBeenCalledTimes(1)
  })
})
