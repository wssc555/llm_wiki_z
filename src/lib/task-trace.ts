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
 *
 * Sub-steps (`TraceStep.subSteps`) refine one step into sequential phases.
 * Invariant: at most one sub-step per trace is `running` at a time, and
 * sub-steps are appended in execution order. Small or rare work inside the
 * step (warning-log append, checkpoint save) is intentionally not traced, so
 * zero running sub-steps on a running step does not mean it is stalled.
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
  /**
   * Finer-grained phases inside a step, appended in execution order.
   * Only steps that report sub-steps have them (currently `write`);
   * absent for legacy traces written by older builds.
   */
  subSteps?: TraceSubStep[]
}

export type TraceSubStepStatus = "running" | "done" | "failed"

/** Fixed write-phase sub-steps; each maps to an i18n label key. */
export type FixedSubStepId =
  | "migrate"
  | "repair"
  | "aggregates"
  | "log"
  | "summary"
  | "images"
  | "fileTree"

/** Sub-step id: a fixed phase, or `file:<final relative path>` per written page. */
export type TraceSubStepId = FixedSubStepId | `file:${string}`

export interface TraceSubStep {
  /**
   * Stable id. Re-beginning an existing id restarts it in place (last
   * attempt wins): the earlier duration/error is discarded.
   */
  id: TraceSubStepId
  /**
   * Display parameter for parameterized labels — the final relative path of
   * a per-file entry. Fixed phases resolve their label through i18n.
   */
  label?: string
  status: TraceSubStepStatus
  startedAt?: number
  endedAt?: number
  /** Whole milliseconds, only set once the sub-step reached a terminal state. */
  durationMs?: number
  /** Failure summary, only for `failed`. */
  error?: string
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

function updateSubStep(
  trace: TaskTrace,
  stepId: TraceStepId,
  subId: TraceSubStepId,
  patch: (sub: TraceSubStep | undefined) => TraceSubStep | undefined,
): TaskTrace {
  return updateStep(trace, stepId, (step) => {
    const subSteps = step.subSteps ?? []
    const index = subSteps.findIndex((sub) => sub.id === subId)
    const current = index >= 0 ? subSteps[index] : undefined
    const base = patch(current)
    if (base === undefined || base === current) return step
    const nextSubSteps =
      index >= 0 ? subSteps.map((sub, i) => (i === index ? base : sub)) : [...subSteps, base]
    return { ...step, subSteps: nextSubSteps }
  })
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
      ...step,
      status: "skipped",
      ...(step.startedAt === undefined
        ? {}
        : { endedAt: at, durationMs: stepDurationMs(step.startedAt, at) }),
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

// ── Sub-steps (phases inside one step, e.g. the write step) ──────────

/**
 * Marks a sub-step running, appending it to the parent's list in execution
 * order. Re-beginning an existing id restarts it in place (last attempt wins).
 */
export function beginSubStep(
  trace: TaskTrace,
  stepId: TraceStepId,
  subId: TraceSubStepId,
  label?: string,
  at: number = now(),
): TaskTrace {
  return updateSubStep(trace, stepId, subId, (sub) => ({
    id: subId,
    label: label ?? sub?.label,
    status: "running",
    startedAt: at,
  }))
}

/** Terminal `done` with the measured wall-clock duration. */
export function endSubStep(
  trace: TaskTrace,
  stepId: TraceStepId,
  subId: TraceSubStepId,
  at: number = now(),
): TaskTrace {
  return updateSubStep(trace, stepId, subId, (sub) => {
    if (sub?.status !== "running") return sub
    return {
      ...sub,
      status: "done",
      endedAt: at,
      durationMs: stepDurationMs(sub.startedAt ?? at, at),
    }
  })
}

/** Terminal `failed`; keeps the elapsed time so the panel can show the cost. */
export function failSubStep(
  trace: TaskTrace,
  stepId: TraceStepId,
  subId: TraceSubStepId,
  error?: string,
  at: number = now(),
): TaskTrace {
  return updateSubStep(trace, stepId, subId, (sub) =>
    sub?.status === "done"
      ? sub
      : {
          ...(sub ?? { id: subId }),
          status: "failed",
          endedAt: at,
          durationMs:
            sub?.startedAt === undefined ? undefined : stepDurationMs(sub.startedAt, at),
          error: error ?? sub?.error,
        },
  )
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
  const steps = trace.steps.map((step) => {
    let next = step
    if (step.status === "running") {
      next = {
        ...step,
        status: "failed" as const,
        endedAt: at,
        durationMs: step.startedAt === undefined ? undefined : stepDurationMs(step.startedAt, at),
        error: error ?? step.error,
      }
    }
    // Sub-steps outlive no step: close any left running so the panel never
    // shows a spinner after the trace ended.
    if (next.subSteps?.some((sub) => sub.status === "running")) {
      next = {
        ...next,
        subSteps: next.subSteps.map((sub) =>
          sub.status === "running"
            ? {
                ...sub,
                status: "failed" as const,
                endedAt: at,
                durationMs:
                  sub.startedAt === undefined ? undefined : stepDurationMs(sub.startedAt, at),
                error: error ?? sub.error,
              }
            : sub,
        ),
      }
    }
    return next
  })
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

/**
 * i18n label keys for the fixed write-phase sub-steps. Per-file entries use
 * the `file:<path>` id shape and resolve through `TRACE_FILE_SUB_STEP_LABEL_KEY`
 * with the path as the interpolation parameter.
 */
export const TRACE_SUB_STEP_LABEL_KEYS: Record<FixedSubStepId, string> = {
  migrate: "activity.taskDetails.subSteps.migrate",
  repair: "activity.taskDetails.subSteps.repair",
  aggregates: "activity.taskDetails.subSteps.aggregates",
  log: "activity.taskDetails.subSteps.log",
  summary: "activity.taskDetails.subSteps.summary",
  images: "activity.taskDetails.subSteps.images",
  fileTree: "activity.taskDetails.subSteps.fileTree",
}

export const TRACE_FILE_SUB_STEP_PREFIX = "file:"

export const TRACE_FILE_SUB_STEP_LABEL_KEY = "activity.taskDetails.subSteps.file"

/** Builds the sub-step id for a per-file write entry (label = final path). */
export function fileSubStepId(relativePath: string): TraceSubStepId {
  return `${TRACE_FILE_SUB_STEP_PREFIX}${relativePath}`
}

/** True for per-file write entries (`file:<path>`). */
export function isFileSubStepId(subId: string): boolean {
  return subId.startsWith(TRACE_FILE_SUB_STEP_PREFIX)
}

/**
 * Resolves the display label of a sub-step row: per-file entries interpolate
 * the path into `{{path}}`; fixed phases use their i18n key; an unknown id
 * (trace written by a different build) falls back to its raw label.
 */
export function resolveSubStepLabel(
  sub: TraceSubStep,
  t: (key: string, params?: Record<string, string>) => string,
): string {
  if (isFileSubStepId(sub.id)) {
    const path = sub.label ?? sub.id.slice(TRACE_FILE_SUB_STEP_PREFIX.length)
    return t(TRACE_FILE_SUB_STEP_LABEL_KEY, { path })
  }
  if (Object.prototype.hasOwnProperty.call(TRACE_SUB_STEP_LABEL_KEYS, sub.id)) {
    return t(TRACE_SUB_STEP_LABEL_KEYS[sub.id as FixedSubStepId])
  }
  return sub.label ?? sub.id
}
