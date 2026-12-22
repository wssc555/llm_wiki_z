/**
 * Live per-task ingest trace store (design doc 需求 1 / §5.1).
 *
 * Worker trace events update this browser view; the task detail panel
 * subscribes and re-renders. Session-scoped by design (Q4): the
 * data mirrors `IngestTask` — gone when the app restarts, never persisted.
 */
import { create } from "zustand"
import {
  appendReasoning,
  beginStep,
  beginSubStep,
  createTrace,
  endStep,
  endSubStep,
  failSubStep,
  finishTrace,
  skipStep,
  type TaskTrace,
  type TraceStepId,
  type TraceSubStepId,
} from "@/lib/task-trace"

/** Reasoning flushes at most this often so a token stream cannot re-render
 *  the whole dock 50×/s. */
const REASONING_FLUSH_MS = 200

interface TaskTraceState {
  traces: Record<string, TaskTrace>
  /** Panel currently open for this task id (`null` = closed). */
  detailTaskId: string | null
  openDetail: (taskId: string) => void
  closeDetail: () => void
  /** Creates (or returns) the trace for a task and marks it as started. */
  startTrace: (taskId: string) => void
  beginStep: (taskId: string, stepId: TraceStepId) => void
  endStep: (taskId: string, stepId: TraceStepId) => void
  skipStep: (taskId: string, stepId: TraceStepId) => void
  /** Sub-step marks inside one step (currently the write step). */
  beginSubStep: (
    taskId: string,
    stepId: TraceStepId,
    subId: TraceSubStepId,
    label?: string,
  ) => void
  endSubStep: (taskId: string, stepId: TraceStepId, subId: TraceSubStepId) => void
  failSubStep: (
    taskId: string,
    stepId: TraceStepId,
    subId: TraceSubStepId,
    error?: string,
  ) => void
  /** Marks `current` (or an explicit step) failed and closes the trace. */
  finishTrace: (taskId: string, error?: string) => void
  queueReasoning: (taskId: string, stepId: TraceStepId, chunk: string) => void
  /** Drops traces for tasks that left the queue. */
  retainTasks: (taskIds: ReadonlySet<string>) => void
  clear: () => void
}

/** Buffered reasoning chunks: taskId → stepId → pending text. */
const reasoningBuffer = new Map<string, Map<TraceStepId, string>>()
let reasoningTimer: ReturnType<typeof setTimeout> | null = null
/** Tasks whose buffered reasoning must be flushed before the next state read. */
let bufferedTaskIds = new Set<string>()

function flushReasoning(): void {
  reasoningTimer = null
  const pending = new Map(reasoningBuffer)
  const taskIds = new Set(bufferedTaskIds)
  reasoningBuffer.clear()
  bufferedTaskIds = new Set()
  if (pending.size === 0) return
  useTaskTraceStore.setState((state) => {
    const traces = { ...state.traces }
    for (const taskId of taskIds) {
      const trace = traces[taskId]
      const perStep = pending.get(taskId)
      if (!trace || !perStep) continue
      let next = trace
      for (const [stepId, chunk] of perStep) next = appendReasoning(next, stepId, chunk)
      traces[taskId] = next
    }
    return { traces }
  })
}

export const useTaskTraceStore = create<TaskTraceState>((set, get) => ({
  traces: {},
  detailTaskId: null,

  openDetail: (taskId) => set({ detailTaskId: taskId }),
  closeDetail: () => set({ detailTaskId: null }),

  startTrace: (taskId) => {
    const existing = get().traces[taskId]
    if (existing && existing.endedAt === undefined) return
    set((state) => ({ traces: { ...state.traces, [taskId]: createTrace(taskId) } }))
  },

  beginStep: (taskId, stepId) => {
    set((state) => {
      const trace = state.traces[taskId]
      // An untraced task (queue restored before app start) still gets a panel.
      const base = trace ?? createTrace(taskId)
      return { traces: { ...state.traces, [taskId]: beginStep(base, stepId) } }
    })
  },

  endStep: (taskId, stepId) => {
    set((state) => {
      const trace = state.traces[taskId]
      if (!trace) return state
      return { traces: { ...state.traces, [taskId]: endStep(trace, stepId) } }
    })
  },

  skipStep: (taskId, stepId) => {
    set((state) => {
      const trace = state.traces[taskId]
      if (!trace) return state
      return { traces: { ...state.traces, [taskId]: skipStep(trace, stepId) } }
    })
  },

  beginSubStep: (taskId, stepId, subId, label) => {
    set((state) => {
      const trace = state.traces[taskId]
      const base = trace ?? createTrace(taskId)
      return {
        traces: { ...state.traces, [taskId]: beginSubStep(base, stepId, subId, label) },
      }
    })
  },

  endSubStep: (taskId, stepId, subId) => {
    set((state) => {
      const trace = state.traces[taskId]
      if (!trace) return state
      return {
        traces: { ...state.traces, [taskId]: endSubStep(trace, stepId, subId) },
      }
    })
  },

  failSubStep: (taskId, stepId, subId, error) => {
    set((state) => {
      const trace = state.traces[taskId]
      if (!trace) return state
      return {
        traces: { ...state.traces, [taskId]: failSubStep(trace, stepId, subId, error) },
      }
    })
  },

  finishTrace: (taskId, error) => {
    // Reasoning that arrived just before the failure must not be lost.
    if (reasoningBuffer.has(taskId)) flushReasoning()
    set((state) => {
      const trace = state.traces[taskId]
      if (!trace || trace.endedAt !== undefined) return state
      return { traces: { ...state.traces, [taskId]: finishTrace(trace, undefined, error) } }
    })
  },

  queueReasoning: (taskId, stepId, chunk) => {
    if (!chunk) return
    const perTask = reasoningBuffer.get(taskId) ?? new Map<TraceStepId, string>()
    perTask.set(stepId, (perTask.get(stepId) ?? "") + chunk)
    reasoningBuffer.set(taskId, perTask)
    bufferedTaskIds.add(taskId)
    if (reasoningTimer === null) {
      reasoningTimer = setTimeout(flushReasoning, REASONING_FLUSH_MS)
    }
  },

  retainTasks: (taskIds) => {
    const { traces, detailTaskId } = get()
    const entries = Object.entries(traces)
    const kept = entries.filter(([taskId]) => taskIds.has(taskId))
    const detailStale = detailTaskId !== null && !taskIds.has(detailTaskId)
    if (kept.length === entries.length) {
      if (detailStale) set({ detailTaskId: null })
      return
    }
    set({
      traces: Object.fromEntries(kept),
      detailTaskId: detailStale ? null : detailTaskId,
    })
  },

  clear: () => {
    reasoningBuffer.clear()
    bufferedTaskIds = new Set()
    if (reasoningTimer !== null) {
      clearTimeout(reasoningTimer)
      reasoningTimer = null
    }
    set({ traces: {}, detailTaskId: null })
  },
}))

/** Producer-side facade used by `ingest.ts` — safe to call with a null task. */
export interface IngestTraceRecorder {
  begin: (stepId: TraceStepId) => void
  end: (stepId: TraceStepId) => void
  skip: (stepId: TraceStepId) => void
  reasoning: (stepId: TraceStepId, chunk: string) => void
  /** Sub-step marks inside one step; see `TraceSubStep`. */
  beginSub: (stepId: TraceStepId, subId: TraceSubStepId, label?: string) => void
  endSub: (stepId: TraceStepId, subId: TraceSubStepId) => void
  failSub: (stepId: TraceStepId, subId: TraceSubStepId, error?: string) => void
}

/** Full snapshots make replay idempotent even after an SSE reconnect. */
export function replayIngestTraceEvent(payload: Record<string, unknown>): void {
  const taskId = payload.taskId
  const trace = payload.trace as TaskTrace | undefined
  if (typeof taskId !== "string" || !trace || trace.taskId !== taskId || !Array.isArray(trace.steps)) return
  reasoningBuffer.delete(taskId)
  bufferedTaskIds.delete(taskId)
  useTaskTraceStore.setState((state) => ({ traces: { ...state.traces, [taskId]: trace } }))
}

/**
 * Returns a recorder bound to `taskId`, or a no-op recorder when the ingest
 * was started outside the queue (tests, one-off CLI paths) — the pipeline
 * must never branch on whether tracing is enabled.
 */
export function createIngestTraceRecorder(taskId?: string | null): IngestTraceRecorder {
  if (!taskId) {
    return {
      begin: () => {},
      end: () => {},
      skip: () => {},
      reasoning: () => {},
      beginSub: () => {},
      endSub: () => {},
      failSub: () => {},
    }
  }
  const store = useTaskTraceStore.getState()
  store.startTrace(taskId)
  return {
    begin: (stepId) => useTaskTraceStore.getState().beginStep(taskId, stepId),
    end: (stepId) => useTaskTraceStore.getState().endStep(taskId, stepId),
    skip: (stepId) => useTaskTraceStore.getState().skipStep(taskId, stepId),
    reasoning: (stepId, chunk) =>
      useTaskTraceStore.getState().queueReasoning(taskId, stepId, chunk),
    beginSub: (stepId, subId, label) =>
      useTaskTraceStore.getState().beginSubStep(taskId, stepId, subId, label),
    endSub: (stepId, subId) =>
      useTaskTraceStore.getState().endSubStep(taskId, stepId, subId),
    failSub: (stepId, subId, error) =>
      useTaskTraceStore.getState().failSubStep(taskId, stepId, subId, error),
  }
}

