import { currentPipeline } from "./context"
import type { IngestTraceRecorder } from "@/stores/task-trace-store"
import {
  createTrace, beginStep, endStep, skipStep, appendReasoning,
  beginSubStep, endSubStep, failSubStep, finishTrace,
  type TaskTrace,
} from "@/lib/task-trace"

const traces = new Map<string, TaskTrace>()

export function finishWorkerTrace(taskId: string, error?: string): void {
  const context = currentPipeline()
  const key = `${context.state.project!.id}:${taskId}`
  const trace = traces.get(key)
  if (!trace) return
  context.emit({ name: "ingest://trace", payload: {
    projectId: context.state.project!.id, taskId, trace: finishTrace(trace, undefined, error),
  } })
  traces.delete(key)
}

export function createIngestTraceRecorder(taskId?: string | null): IngestTraceRecorder {
  const context = currentPipeline()
  const mark = (reduce: (trace: TaskTrace) => TaskTrace) => {
    if (!taskId) return
    const key = `${context.state.project!.id}:${taskId}`
    const trace = reduce(traces.get(key) ?? createTrace(taskId))
    traces.set(key, trace)
    context.emit({ name: "ingest://trace", payload: {
      projectId: context.state.project!.id, taskId, trace,
    } })
  }
  return {
    begin: (stepId) => mark((trace) => beginStep(trace, stepId)),
    end: (stepId) => mark((trace) => endStep(trace, stepId)),
    skip: (stepId) => mark((trace) => skipStep(trace, stepId)),
    reasoning: (stepId, chunk) => mark((trace) => appendReasoning(trace, stepId, chunk)),
    beginSub: (stepId, subId, label) => mark((trace) => beginSubStep(trace, stepId, subId, label)),
    endSub: (stepId, subId) => mark((trace) => endSubStep(trace, stepId, subId)),
    failSub: (stepId, subId, error) => mark((trace) => failSubStep(trace, stepId, subId, error)),
  }
}
