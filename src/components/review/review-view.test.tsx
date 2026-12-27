// @vitest-environment happy-dom
import { act } from "react"
import { createRoot, type Root } from "react-dom/client"
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest"
import i18n from "@/i18n"
import type { IngestTask } from "@/lib/ingest-queue"
import type { ReviewItem } from "@/stores/review-store"

const mocks = vi.hoisted(() => {
  const listeners = new Set<(tasks: readonly IngestTask[]) => void>()
  const state = {
    tasks: [] as IngestTask[],
    confirm: vi.fn(async () => true),
    alert: vi.fn(async () => {}),
    enqueue: vi.fn(async () => "rebuild-1"),
    cancel: vi.fn(async () => 1),
    loadReview: vi.fn(async () => [] as ReviewItem[]),
  }
  const emit = (tasks: IngestTask[]) => {
    state.tasks = tasks
    for (const listener of listeners) listener([...tasks])
  }
  return { state, listeners, emit }
})

vi.mock("@/lib/ingest-queue", () => ({
  getQueue: () => mocks.state.tasks,
  subscribeIngestQueue: (listener: (tasks: readonly IngestTask[]) => void) => {
    mocks.listeners.add(listener)
    listener(mocks.state.tasks)
    return () => { mocks.listeners.delete(listener) }
  },
  enqueueReviewRebuild: mocks.state.enqueue,
  cancelTasks: mocks.state.cancel,
}))
vi.mock("@/stores/app-dialog-store", () => ({
  useAppDialog: () => ({ confirm: mocks.state.confirm, alert: mocks.state.alert }),
}))
vi.mock("@/lib/persist", () => ({ loadReviewItems: mocks.state.loadReview }))

import { ReviewView } from "./review-view"
import { useReviewStore } from "@/stores/review-store"
import { useWikiStore } from "@/stores/wiki-store"

let container: HTMLDivElement
let root: Root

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

function clickButton(label: string): void {
  const button = [...container.querySelectorAll("button")].find((candidate) =>
    candidate.textContent?.includes(label),
  )
  if (!button) throw new Error(`Button not found: ${label}`)
  button.click()
}

beforeEach(async () => {
  Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true })
  await i18n.changeLanguage("en")
  mocks.state.tasks = []
  mocks.state.confirm.mockResolvedValue(true)
  mocks.state.alert.mockResolvedValue(undefined)
  mocks.state.enqueue.mockResolvedValue("rebuild-1")
  mocks.state.cancel.mockResolvedValue(1)
  mocks.state.loadReview.mockResolvedValue([])
  vi.clearAllMocks()
  useReviewStore.setState({ items: [] })
  useWikiStore.setState({
    project: { id: "project-a", name: "Project", path: "/project-a" } as never,
  })
  container = document.createElement("div")
  document.body.appendChild(container)
  root = createRoot(container)
})

afterEach(async () => {
  await act(async () => {
    root.unmount()
  })
  container.remove()
})

describe("ReviewView", () => {
  it("mounts with the empty review state", async () => {
    await act(async () => {
      root.render(<ReviewView />)
    })

    expect(container.textContent).toContain("Review")
    expect(container.textContent).toContain("All clear")
  })

  it("queues selected items as a rebuild task and disables review edits while it runs", async () => {
    const item: ReviewItem = {
      id: "review-1",
      type: "confirm",
      title: "Check",
      description: "Desc",
      options: [{ label: "Resolve", action: "resolve" }],
      resolved: false,
      createdAt: 1,
    }
    useReviewStore.setState({ items: [item] })

    await act(async () => {
      root.render(<ReviewView />)
    })

    const checkboxes = [...container.querySelectorAll<HTMLInputElement>('input[type="checkbox"]')]
    await act(async () => {
      checkboxes[checkboxes.length - 1].click()
    })
    await act(async () => {
      clickButton("Rebuild selected")
      await Promise.resolve()
    })

    expect(mocks.state.confirm).toHaveBeenCalledWith(expect.objectContaining({
      message: expect.stringContaining("1"),
      variant: "destructive",
    }))
    expect(mocks.state.enqueue).toHaveBeenCalledWith("project-a", [{
      id: "review-1",
      type: "confirm",
      title: "Check",
      description: "Desc",
    }])

    await act(async () => {
      mocks.emit([rebuildTask("processing", { phase: "llm", done: 1, total: 2 })])
    })
    expect(container.textContent).toContain("LLM review 1 / 2")
    const optionButton = [...container.querySelectorAll("button")].find((button) =>
      button.textContent?.includes("Resolve"),
    ) as HTMLButtonElement | undefined
    expect(optionButton?.disabled).toBe(true)
    const rebuildButton = [...container.querySelectorAll("button")].find((button) =>
      button.textContent?.includes("Rebuild selected"),
    ) as HTMLButtonElement | undefined
    expect(rebuildButton?.disabled).toBe(true)

    await act(async () => {
      clickButton("Cancel")
    })
    expect(mocks.state.cancel).toHaveBeenCalledWith(["rebuild-1"])

    const finalResult = {
      phase: "done",
      done: 2,
      total: 2,
      counts: { ruleDeleted: 1, llmDeleted: 0, updated: 0, kept: 1, unprocessed: 0 },
      failures: [],
      llmSkipped: false,
      cancelled: false,
    }
    await act(async () => {
      mocks.emit([rebuildTask("done", finalResult)])
      await Promise.resolve()
    })
    await act(async () => {
      await Promise.resolve()
    })

    expect(document.body.textContent).toContain("Rebuild complete")
  })
})
