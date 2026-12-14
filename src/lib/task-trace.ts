/**
 * Pure model + reducers for the per-task ingest trace (design doc 需求 1).
 *
 * The ingest pipeline lives entirely in the front end (`ingest.ts`), so the
 * only way to show "which step is running / how long did it take" is to post
 * timing marks from the pipeline into a live store. This module holds the
 * shape and the pure transitions; `task-trace-store.ts` owns the zustand
 * wrapper, and `ingest.ts` is the only producer.
 *
 * Timing unit: `performance.now()` deltas, rounded to whole milliseconds
 * (design doc §5.1 / Q2 — wall clock, waiting for the LLM included).
 */

/** The nine user-visible pipeline steps, in display order. */
export type TraceStepId =
  | "read"
  | "parse"
  | "images"
  | "analyze"
  | "generate"
  | "write"
  | "review"
  | "cache"
  | "embed"

/**
 * Display order. Deliberately the order the panel renders, which is the
 * conceptual chain (read → parse → …) rather than the literal execution
 * order: the PDF engine parse technically runs before the text read, but both
 * land in `done` and users think of the parse as following the read.
 *
 * Step semantics: `cache` is the "save cache" WRITE step — on a cache HIT the
 * write is skipped, so the panel marks the step `skipped` even though the
 * cache lookup itself ran (ingest.ts cache-hit fast path).
 */
export const TRACE_STEP_IDS: readonly TraceStepId[] = [
  "read",
  "parse",
  "images",
  "analyze",
  "generate",
  "write",
  "review",
  "cache",
  "embed",
]

export type TraceStepStatus = "pending" | "running" | "done" | "skipped" | "failed"

export interface TraceStep {
  id: TraceStepId
  status: TraceStepStatus
  /** `performance.now()` at the step start. */
  startedAt?: number
  endedAt?: number
  /** Whole milliseconds, only set once the step reached a terminal state. */
  durationMs?: number
  /** Failure summary, only for `failed`. */
  error?: string
  /** Chain-of-thought accumulated during this step (LLM steps only). */
  reasoning?: string
}

export interface TaskTrace {
  taskId: string
  steps: TraceStep[]
  currentStepId?: TraceStepId
  startedAt: number
  endedAt?: number
  /** Total wall clock in ms, set once the trace is finished. */
  durationMs?: number
}

/** Cap on accumulated reasoning per step — providers can stream megabytes. */
export const MAX_REASONING_CHARS = 20_000

function now(): number {
  return typeof performance !== "undefined" ? performance.now() : Date.now()
}

export function createTrace(taskId: string, at: number = now()): TaskTrace {
  return {
    taskId,
    steps: TRACE_STEP_IDS.map((id) => ({ id, status: "pending" })),
    startedAt: at,
  }
}

function updateStep(
  trace: TaskTrace,
  stepId: TraceStepId,
  patch: (step: TraceStep) => TraceStep,
): TaskTrace {
  let changed = false
  const steps = trace.steps.map((step) => {
    if (step.id !== stepId) return step
    changed = true
    return patch(step)
  })
  return changed ? { ...trace, steps } : trace
}

/** Rounds a start/end pair to whole milliseconds. */
export function stepDurationMs(startedAt: number, endedAt: number): number {
  return Math.max(0, Math.round(endedAt - startedAt))
}

/** Marks a step as running and makes it the panel's highlighted row. */
export function beginStep(trace: TaskTrace, stepId: TraceStepId, at: number = now()): TaskTrace {
  return {
    ...updateStep(trace, stepId, () => ({
      id: stepId,
      status: "running",
      startedAt: at,
    })),
    currentStepId: stepId,
  }
}

/** Terminal `done` with the measured wall-clock duration. */
export function endStep(trace: TaskTrace, stepId: TraceStepId, at: number = now()): TaskTrace {
  const next = updateStep(trace, stepId, (step) => {
    if (step.status !== "running") return step
    return {
      ...step,
      status: "done",
      endedAt: at,
      durationMs: stepDurationMs(step.startedAt ?? at, at),
    }
  })
  return next.currentStepId === stepId ? { ...next, currentStepId: undefined } : next
}

/** Terminal `skipped` — optional steps that the configuration turned off. */
export function skipStep(trace: TaskTrace, stepId: TraceStepId, at: number = now()): TaskTrace {
  const next = updateStep(trace, stepId, (step) => {
    if (step.status === "done" || step.status === "failed") return step
    return {
      id: stepId,
      status: "skipped",
      ...(step.startedAt === undefined
        ? {}
        : { startedAt: step.startedAt, endedAt: at, durationMs: stepDurationMs(step.startedAt, at) }),
    }
  })
  return next.currentStepId === stepId ? { ...next, currentStepId: undefined } : next
}

/** Terminal `failed`; keeps the elapsed time so the panel can show the cost. */
export function failStep(
  trace: TaskTrace,
  stepId: TraceStepId,
  at: number = now(),
  error?: string,
): TaskTrace {
  const next = updateStep(trace, stepId, (step) =>
    step.status === "done"
      ? step
      : {
          ...step,
          status: "failed",
          endedAt: at,
          durationMs: step.startedAt === undefined ? undefined : stepDurationMs(step.startedAt, at),
          error: error ?? step.error,
        },
  )
  return next.currentStepId === stepId ? { ...next, currentStepId: undefined } : next
}

/** Accumulates streamed chain-of-thought. No-op once the step is terminal. */
export function appendReasoning(
  trace: TaskTrace,
  stepId: TraceStepId,
  chunk: string,
): TaskTrace {
  if (!chunk) return trace
  return updateStep(trace, stepId, (step) => {
    if (step.status === "done" || step.status === "skipped" || step.status === "failed") return step
    const current = step.reasoning ?? ""
    if (current.length >= MAX_REASONING_CHARS) return step
    return {
      ...step,
      reasoning: (current + chunk).slice(0, MAX_REASONING_CHARS),
    }
  })
}

/**
 * Closes the trace. Every step left `running` becomes `failed` (the pipeline
 * threw before its `endStep`) and steps never reached stay `pending`.
 */
export function finishTrace(
  trace: TaskTrace,
  at: number = now(),
  error?: string,
): TaskTrace {
  if (trace.endedAt !== undefined) return trace
  const steps = trace.steps.map((step) =>
    step.status === "running"
      ? {
          ...step,
          status: "failed" as const,
          endedAt: at,
          durationMs: step.startedAt === undefined ? undefined : stepDurationMs(step.startedAt, at),
          error: error ?? step.error,
        }
      : step,
  )
  return {
    ...trace,
    steps,
    currentStepId: undefined,
    endedAt: at,
    durationMs: stepDurationMs(trace.startedAt, at),
  }
}

/** Total elapsed time of a still-running trace (for the live panel header). */
export function traceElapsedMs(trace: TaskTrace, at: number = now()): number {
  return stepDurationMs(trace.startedAt, trace.endedAt ?? at)
}

/** Steps that finished with a measurable duration — used by tests/summaries. */
export function sumStepDurations(trace: TaskTrace): number {
  return trace.steps.reduce((total, step) => total + (step.durationMs ?? 0), 0)
}

/** i18n label key per step. */
export const TRACE_STEP_LABEL_KEYS: Record<TraceStepId, string> = {
  read: "activity.taskDetails.steps.read",
  parse: "activity.taskDetails.steps.parse",
  images: "activity.taskDetails.steps.images",
  analyze: "activity.taskDetails.steps.analyze",
  generate: "activity.taskDetails.steps.generate",
  write: "activity.taskDetails.steps.write",
  review: "activity.taskDetails.steps.review",
  cache: "activity.taskDetails.steps.cache",
  embed: "activity.taskDetails.steps.embed",
}
