import { describe, expect, it } from "vitest"
import en from "../i18n/en.json"
import {
  MAX_REASONING_CHARS,
  TRACE_FILE_SUB_STEP_LABEL_KEY,
  TRACE_STEP_IDS,
  TRACE_SUB_STEP_LABEL_KEYS,
  appendReasoning,
  beginStep,
  beginSubStep,
  createTrace,
  endStep,
  endSubStep,
  failStep,
  failSubStep,
  fileSubStepId,
  finishTrace,
  isFileSubStepId,
  resolveSubStepLabel,
  skipStep,
  stepDurationMs,
  sumStepDurations,
  traceElapsedMs,
  type TraceSubStep,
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

describe("write sub-steps", () => {
  const writeSteps = (trace: ReturnType<typeof createTrace>) =>
    trace.steps.find((step) => step.id === "write")

  it("appends sub-steps in execution order and records durations", () => {
    let trace = beginStep(createTrace("t", 0), "write", 0)
    trace = beginSubStep(trace, "write", "migrate", undefined, 100)
    trace = endSubStep(trace, "write", "migrate", 115)
    trace = beginSubStep(trace, "write", fileSubStepId("wiki/a.md"), "wiki/a.md", 115)
    trace = endSubStep(trace, "write", fileSubStepId("wiki/a.md"), 2_000)
    const step = writeSteps(trace)
    expect(step?.subSteps?.map((sub) => sub.id)).toEqual([
      "migrate",
      "file:wiki/a.md",
    ])
    expect(step?.subSteps?.[0]).toMatchObject({ status: "done", durationMs: 15 })
    expect(step?.subSteps?.[1]).toMatchObject({
      status: "done",
      label: "wiki/a.md",
      durationMs: 1_885,
    })
  })

  it("ending a sub-step that never began is a no-op", () => {
    let trace = beginStep(createTrace("t", 0), "write", 0)
    trace = endSubStep(trace, "write", "migrate", 10)
    expect(writeSteps(trace)?.subSteps).toBeUndefined()
  })

  it("double end keeps the first duration", () => {
    let trace = beginStep(createTrace("t", 0), "write", 0)
    trace = beginSubStep(trace, "write", "migrate", undefined, 100)
    trace = endSubStep(trace, "write", "migrate", 200)
    trace = endSubStep(trace, "write", "migrate", 900)
    expect(writeSteps(trace)?.subSteps?.[0]).toMatchObject({
      status: "done",
      endedAt: 200,
      durationMs: 100,
    })
  })

  it("fail keeps the elapsed time and the reason", () => {
    let trace = beginStep(createTrace("t", 0), "write", 0)
    trace = beginSubStep(trace, "write", "file:wiki/b.md", "wiki/b.md", 100)
    trace = failSubStep(trace, "write", "file:wiki/b.md", "disk full", 400)
    expect(writeSteps(trace)?.subSteps?.[0]).toMatchObject({
      status: "failed",
      durationMs: 300,
      error: "disk full",
    })
  })

  it("failing a done sub-step is a no-op", () => {
    let trace = beginStep(createTrace("t", 0), "write", 0)
    trace = beginSubStep(trace, "write", "log", undefined, 100)
    trace = endSubStep(trace, "write", "log", 200)
    trace = failSubStep(trace, "write", "log", "late error", 900)
    expect(writeSteps(trace)?.subSteps?.[0]).toMatchObject({
      status: "done",
      durationMs: 100,
    })
    expect(writeSteps(trace)?.subSteps?.[0].error).toBeUndefined()
  })

  it("re-beginning a terminal sub-step restarts it", () => {
    let trace = beginStep(createTrace("t", 0), "write", 0)
    trace = beginSubStep(trace, "write", "file:wiki/c.md", "wiki/c.md", 100)
    trace = endSubStep(trace, "write", "file:wiki/c.md", 200)
    trace = beginSubStep(trace, "write", "file:wiki/c.md", undefined, 300)
    const sub = writeSteps(trace)?.subSteps?.[0]
    expect(sub).toMatchObject({ status: "running", startedAt: 300, label: "wiki/c.md" })
    expect(sub?.durationMs).toBeUndefined()
    expect(sub?.endedAt).toBeUndefined()
  })

  it("finishTrace fails running sub-steps but leaves finished ones intact", () => {
    let trace = createTrace("t", 0)
    trace = beginStep(trace, "write", 0)
    trace = beginSubStep(trace, "write", "migrate", undefined, 50)
    trace = endSubStep(trace, "write", "migrate", 80)
    trace = beginSubStep(trace, "write", "aggregates", undefined, 100)
    trace = finishTrace(trace, 500, "boom")
    const step = writeSteps(trace)
    expect(step?.status).toBe("failed")
    expect(step?.subSteps?.[0]).toMatchObject({ status: "done", durationMs: 30 })
    expect(step?.subSteps?.[1]).toMatchObject({ status: "failed", durationMs: 400, error: "boom" })
    expect(trace.durationMs).toBe(500)
  })
})

describe("sub-step ids and labels", () => {
  it("builds and recognises per-file ids without leaking the prefix into the label", () => {
    const id = fileSubStepId("wiki/entities/foo.md")
    expect(id).toBe("file:wiki/entities/foo.md")
    expect(isFileSubStepId(id)).toBe(true)
    expect(isFileSubStepId("migrate")).toBe(false)
  })

  const echoT = (key: string, params?: Record<string, string>) =>
    params ? `${key}|${JSON.stringify(params)}` : key

  it("resolves fixed phases through their i18n keys", () => {
    const sub: TraceSubStep = { id: "log", status: "done" }
    expect(resolveSubStepLabel(sub, echoT)).toBe(TRACE_SUB_STEP_LABEL_KEYS.log)
  })

  it("interpolates the path for per-file entries, with or without an explicit label", () => {
    const withLabel: TraceSubStep = { id: "file:wiki/a.md", label: "wiki/a.md", status: "done" }
    const withoutLabel: TraceSubStep = { id: "file:wiki/b.md", status: "done" }
    expect(resolveSubStepLabel(withLabel, echoT)).toBe(
      `${TRACE_FILE_SUB_STEP_LABEL_KEY}|{"path":"wiki/a.md"}`,
    )
    // Missing label must not render the raw `file:` prefix into the path.
    expect(resolveSubStepLabel(withoutLabel, echoT)).toBe(
      `${TRACE_FILE_SUB_STEP_LABEL_KEY}|{"path":"wiki/b.md"}`,
    )
  })

  it("falls back to the raw label for ids unknown to this build", () => {
    const unknown: TraceSubStep = { id: "future" as TraceSubStep["id"], label: "future phase", status: "done" }
    const bare: TraceSubStep = { id: "toString" as TraceSubStep["id"], status: "done" }
    // Prototype keys must not resolve as label keys.
    expect(resolveSubStepLabel(unknown, echoT)).toBe("future phase")
    expect(resolveSubStepLabel(bare, echoT)).toBe("toString")
  })

  it("every label key exists in the en bundle and the file key keeps {{path}}", () => {
    const lookup = (path: string): unknown =>
      path.split(".").reduce<unknown>(
        (value, part) =>
          value !== null && typeof value === "object"
            ? (value as Record<string, unknown>)[part]
            : undefined,
        en,
      )
    for (const key of Object.values(TRACE_SUB_STEP_LABEL_KEYS)) {
      expect(typeof lookup(key), key).toBe("string")
    }
    const fileLabel = lookup(TRACE_FILE_SUB_STEP_LABEL_KEY)
    expect(typeof fileLabel).toBe("string")
    expect(fileLabel as string).toContain("{{path}}")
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
