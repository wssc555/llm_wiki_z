import { describe, expect, it } from "vitest"
import {
  MAX_REASONING_CHARS,
  TRACE_STEP_IDS,
  appendReasoning,
  beginStep,
  createTrace,
  endStep,
  failStep,
  finishTrace,
  skipStep,
  stepDurationMs,
  sumStepDurations,
  traceElapsedMs,
} from "./task-trace"

describe("createTrace", () => {
  it("starts every step pending in the documented order", () => {
    const trace = createTrace("task-1", 1_000)
    expect(trace.steps.map((step) => step.id)).toEqual([...TRACE_STEP_IDS])
    expect(trace.steps.every((step) => step.status === "pending")).toBe(true)
    expect(trace.currentStepId).toBeUndefined()
    expect(trace.startedAt).toBe(1_000)
  })
})

describe("step transitions", () => {
  it("begin → end records a rounded wall-clock duration", () => {
    let trace = createTrace("t", 0)
    trace = beginStep(trace, "read", 1_000)
    expect(trace.currentStepId).toBe("read")
    expect(trace.steps[0].status).toBe("running")
    trace = endStep(trace, "read", 2_284.6)
    expect(trace.steps[0].status).toBe("done")
    expect(trace.steps[0].durationMs).toBe(1_285)
    expect(trace.currentStepId).toBeUndefined()
  })

  it("rounds down sub-millisecond slices instead of showing 0 ms", () => {
    expect(stepDurationMs(10, 10.4)).toBe(0)
    expect(stepDurationMs(10, 10.6)).toBe(1)
    // A clock that appears to move backwards never yields a negative duration.
    expect(stepDurationMs(10, 5)).toBe(0)
  })

  it("ending a step that never started is a no-op", () => {
    const trace = createTrace("t", 0)
    const next = endStep(trace, "analyze", 10)
    expect(next.steps.every((step) => step.status === "pending")).toBe(true)
  })

  it("skip marks optional steps as skipped and clears the highlight", () => {
    let trace = createTrace("t", 0)
    trace = beginStep(trace, "embed", 100)
    trace = skipStep(trace, "embed", 150)
    expect(trace.steps.find((step) => step.id === "embed")?.status).toBe("skipped")
    expect(trace.currentStepId).toBeUndefined()
  })

  it("fail keeps the elapsed time and the reason", () => {
    let trace = createTrace("t", 0)
    trace = beginStep(trace, "generate", 100)
    trace = failStep(trace, "generate", 350, "stream aborted")
    const step = trace.steps.find((item) => item.id === "generate")
    expect(step?.status).toBe("failed")
    expect(step?.durationMs).toBe(250)
    expect(step?.error).toBe("stream aborted")
  })
})

describe("appendReasoning", () => {
  it("accumulates chunks and caps the total length", () => {
    let trace = beginStep(createTrace("t", 0), "analyze", 0)
    trace = appendReasoning(trace, "analyze", "a".repeat(MAX_REASONING_CHARS))
    trace = appendReasoning(trace, "analyze", "overflow")
    const reasoning = trace.steps.find((step) => step.id === "analyze")?.reasoning ?? ""
    expect(reasoning).toHaveLength(MAX_REASONING_CHARS)
    expect(reasoning.includes("overflow")).toBe(false)
  })

  it("ignores reasoning for a finished step", () => {
    let trace = beginStep(createTrace("t", 0), "analyze", 0)
    trace = endStep(trace, "analyze", 10)
    const next = appendReasoning(trace, "analyze", "late")
    expect(next.steps.find((step) => step.id === "analyze")?.reasoning).toBeUndefined()
  })
})

describe("finishTrace", () => {
  it("fails every still-running step and stamps the total duration", () => {
    let trace = createTrace("t", 100)
    trace = beginStep(trace, "read", 100)
    trace = beginStep(trace, "analyze", 200)
    trace = finishTrace(trace, 500, "boom")
    expect(trace.endedAt).toBe(500)
    expect(trace.durationMs).toBe(400)
    expect(trace.currentStepId).toBeUndefined()
    for (const step of trace.steps) {
      if (step.id === "read" || step.id === "analyze") {
        expect(step.status).toBe("failed")
        expect(step.error).toBe("boom")
      } else {
        // Never reached — stays pending so the panel can show it greyed out.
        expect(step.status).toBe("pending")
      }
    }
  })

  it("is idempotent", () => {
    const finished = finishTrace(createTrace("t", 0), 10)
    expect(finishTrace(finished, 20)).toBe(finished)
  })

  it("measures a live trace against the clock until it ends", () => {
    const trace = createTrace("t", 1_000)
    expect(traceElapsedMs(trace, 1_500)).toBe(500)
    expect(traceElapsedMs(finishTrace(trace, 1_200), 9_999)).toBe(200)
  })

  it("sums per-step durations independently of the wall clock", () => {
    let trace = createTrace("t", 0)
    trace = beginStep(trace, "read", 0)
    trace = endStep(trace, "read", 100)
    trace = beginStep(trace, "parse", 100)
    trace = endStep(trace, "parse", 160)
    expect(sumStepDurations(trace)).toBe(160)
  })
})
