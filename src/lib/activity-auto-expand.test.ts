import { describe, expect, it } from "vitest"
import { decideActivityAutoExpand } from "./activity-auto-expand"

function run(state: Parameters<typeof decideActivityAutoExpand>[0]) {
  return decideActivityAutoExpand(state)
}

describe("decideActivityAutoExpand", () => {
  it("expands when the first work appears from an idle state", () => {
    const d = run({
      workCount: 5, runningCount: 0, prevRunning: 0,
      seenWork: 0, collapseLatch: null, expanded: false,
    })
    expect(d.expand).toBe(true)
    expect(d.seenWork).toBe(5)
  })

  it("stays open while work is steady and already expanded", () => {
    const d = run({
      workCount: 5, runningCount: 1, prevRunning: 1,
      seenWork: 5, collapseLatch: null, expanded: true,
    })
    expect(d.expand).toBe(false)
    expect(d.seenWork).toBe(5)
  })

  it("BUG REGRESSION: manual collapse holds while extraction ticks along", () => {
    // User collapsed at work=50. Queue transitions (pending→processing→done)
    // do not change workCount, and a new run starting (running 0→1) must
    // not force the panel open either.
    const tick = run({
      workCount: 50, runningCount: 0, prevRunning: 1,
      seenWork: 50, collapseLatch: 50, expanded: false,
    })
    expect(tick.expand).toBe(false)
    expect(tick.collapseLatch).toBe(50)

    const runStart = run({
      workCount: 50, runningCount: 1, prevRunning: 0,
      seenWork: 50, collapseLatch: 50, expanded: false,
    })
    expect(runStart.expand).toBe(false)
  })

  it("releases the latch when genuinely new work arrives", () => {
    const d = run({
      workCount: 60, runningCount: 0, prevRunning: 0,
      seenWork: 50, collapseLatch: 50, expanded: false,
    })
    expect(d.expand).toBe(true)
    expect(d.collapseLatch).toBeNull()
    expect(d.seenWork).toBe(60)
  })

  it("resets bookkeeping when everything drains so the next batch expands", () => {
    const drained = run({
      workCount: 0, runningCount: 0, prevRunning: 1,
      seenWork: 50, collapseLatch: 50, expanded: false,
    })
    expect(drained.expand).toBe(false)
    expect(drained.seenWork).toBe(0)
    expect(drained.collapseLatch).toBeNull()

    const nextBatch = run({
      workCount: 3, runningCount: 0, prevRunning: 0,
      seenWork: drained.seenWork, collapseLatch: drained.collapseLatch, expanded: false,
    })
    expect(nextBatch.expand).toBe(true)
  })

  it("expands on a task-start transition when not latched", () => {
    const d = run({
      workCount: 5, runningCount: 1, prevRunning: 0,
      seenWork: 5, collapseLatch: null, expanded: false,
    })
    expect(d.expand).toBe(true)
  })

  it("never expands because work shrank (tasks removed by the user)", () => {
    const d = run({
      workCount: 2, runningCount: 0, prevRunning: 0,
      seenWork: 9, collapseLatch: null, expanded: false,
    })
    expect(d.expand).toBe(false)
    expect(d.seenWork).toBe(9)
  })

  it("file-sync error counts as work and expands on first appearance", () => {
    const d = run({
      workCount: 1, runningCount: 0, prevRunning: 0,
      seenWork: 0, collapseLatch: null, expanded: false,
    })
    expect(d.expand).toBe(true)
  })
})
