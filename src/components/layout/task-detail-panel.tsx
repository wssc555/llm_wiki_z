import { useEffect, useMemo, useState } from "react"
import { useTranslation } from "react-i18next"
import {
  AlertCircle, CheckCircle2, ChevronDown, ChevronRight, Loader2, MinusCircle, X,
} from "lucide-react"
import {
  TRACE_STEP_IDS,
  TRACE_STEP_LABEL_KEYS,
  traceElapsedMs,
  type TaskTrace,
  type TraceStep,
  type TraceStepId,
} from "@/lib/task-trace"
import { useTaskTraceStore } from "@/stores/task-trace-store"
import { getFileName } from "@/lib/path-utils"
import type { IngestTask } from "@/lib/ingest-queue"

/** Clock tick for the live elapsed time of a running trace. */
const TICK_MS = 250

/** Promote duration to the largest sensible unit: ms → s → m → h → d. */
function formatDuration(ms: number): string {
  if (ms < 1_000) return `${Math.round(ms)} ms`
  const s = ms / 1_000
  if (Math.round(s) < 60) return `${s < 9.95 ? s.toFixed(1) : Math.round(s)} s`
  const m = ms / 60_000
  if (Math.round(m) < 60) return `${Math.round(m)} m`
  const h = ms / 3_600_000
  if (Math.round(h) < 24) return `${Math.round(h)} h`
  return `${Math.round(ms / 86_400_000)} d`
}

function StatusIcon({ step }: { step: TraceStep }) {
  switch (step.status) {
    case "running":
      return <Loader2 className="h-3 w-3 shrink-0 animate-spin text-primary" />
    case "done":
      return <CheckCircle2 className="h-3 w-3 shrink-0 text-emerald-500" />
    case "skipped":
      return <MinusCircle className="h-3 w-3 shrink-0 text-muted-foreground/50" />
    case "failed":
      return <AlertCircle className="h-3 w-3 shrink-0 text-destructive" />
    default:
      return <span className="h-3 w-3 shrink-0 rounded-full border border-muted-foreground/30" />
  }
}

/**
 * Task detail panel (design doc 需求 1).
 *
 * A light floating panel anchored to the LEFT of the global task dock, so the
 * queue rows behind it stay visible and clickable. It is NOT a modal: opening
 * or closing it never touches the ingest pipeline (A7). All content comes from
 * the live trace store, so it updates without re-clicking the detail button
 * (A5).
 */
export function TaskDetailPanel({ task, onClose }: { task: IngestTask; onClose: () => void }) {
  const { t } = useTranslation()
  const trace = useTaskTraceStore((s) => s.traces[task.id])
  /** `performance.now()` of the last tick — keeps a running panel's total live. */
  const [clock, setClock] = useState(() => performance.now())
  const running = !trace?.endedAt

  useEffect(() => {
    if (!running) return
    const timer = setInterval(() => setClock(performance.now()), TICK_MS)
    return () => clearInterval(timer)
  }, [running])

  useEffect(() => {
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.key === "Escape") onClose()
    }
    window.addEventListener("keydown", onKeyDown)
    return () => window.removeEventListener("keydown", onKeyDown)
  }, [onClose])

  const fileName = getFileName(task.sourcePath)
  const steps = useMemo(() => orderedSteps(trace), [trace])
  const totalMs = trace ? traceElapsedMs(trace, clock) : 0

  return (
    <section
      aria-label={t("activity.taskDetails.title")}
      className="flex max-h-[calc(100vh-2rem)] w-80 max-w-[calc(100vw-1.5rem)] flex-col overflow-hidden rounded-lg border bg-popover text-popover-foreground shadow-xl"
    >
      <header className="flex items-start gap-2 border-b bg-muted/40 px-3 py-2">
        <div className="min-w-0 flex-1">
          <div className="truncate text-xs font-medium" title={task.sourcePath}>{fileName}</div>
          <div className="mt-0.5 flex items-center gap-2 text-[10px] text-muted-foreground">
            <span>{t(`activity.taskStatus.${task.status}`, { defaultValue: task.status })}</span>
            <span className="tabular-nums">
              {t("activity.taskDetails.totalDuration", { duration: formatDuration(totalMs) })}
            </span>
          </div>
        </div>
        <button
          type="button"
          onClick={onClose}
          className="shrink-0 rounded p-0.5 text-muted-foreground hover:bg-accent hover:text-foreground"
          title={t("activity.taskDetails.close")}
          aria-label={t("activity.taskDetails.close")}
        >
          <X className="h-3 w-3" />
        </button>
      </header>

      <div className="overflow-y-auto px-3 py-2">
        {!trace && (
          <p className="py-2 text-[11px] text-muted-foreground">
            {t("activity.taskDetails.noTrace")}
          </p>
        )}
        <ol className="space-y-1">
          {steps.map((step, index) => (
            <TraceStepRow
              key={step.id}
              step={step}
              index={index + 1}
              active={trace?.currentStepId === step.id}
            />
          ))}
        </ol>
      </div>
    </section>
  )
}

function TraceStepRow({ step, index, active }: { step: TraceStep; index: number; active: boolean }) {
  const { t } = useTranslation()
  const [open, setOpen] = useState(false)
  const reasoning = step.reasoning?.trim() ?? ""
  const hasReasoning = reasoning.length > 0 && (step.id === "analyze" || step.id === "generate")

  return (
    <li
      className={`rounded px-1.5 py-1 text-[11px] ${
        active ? "bg-primary/10 ring-1 ring-primary/30" : ""
      }`}
    >
      <div className="flex items-center gap-1.5">
        <span className="w-3 shrink-0 text-right text-[10px] tabular-nums text-muted-foreground/60">
          {index}
        </span>
        <StatusIcon step={step} />
        <span
          className={`min-w-0 flex-1 truncate ${
            step.status === "pending" || step.status === "skipped"
              ? "text-muted-foreground/70"
              : "font-medium"
          }`}
        >
          {t(TRACE_STEP_LABEL_KEYS[step.id])}
        </span>
        <span className="shrink-0 text-[10px] tabular-nums text-muted-foreground">
          {step.status === "skipped"
            ? t("activity.taskDetails.stepSkipped")
            : step.durationMs !== undefined
              ? formatDuration(step.durationMs)
              : ""}
        </span>
        {hasReasoning && (
          <button
            type="button"
            onClick={() => setOpen((current) => !current)}
            className="shrink-0 rounded p-0.5 text-muted-foreground hover:bg-accent hover:text-foreground"
            title={t("activity.taskDetails.reasoning")}
            aria-expanded={open}
          >
            {open
              ? <ChevronDown className="h-3 w-3" />
              : <ChevronRight className="h-3 w-3" />}
          </button>
        )}
      </div>
      {step.status === "failed" && step.error && (
        <div className="mt-0.5 pl-6 whitespace-pre-wrap break-words text-[10px] text-destructive">
          {step.error}
        </div>
      )}
      {hasReasoning && open && (
        <div className="mt-1 ml-6 max-h-40 overflow-y-auto whitespace-pre-wrap break-words rounded border border-border/60 bg-muted/30 p-1.5 text-[10px] leading-relaxed text-muted-foreground">
          {reasoning}
        </div>
      )}
    </li>
  )
}

/** Fixed display order, tolerating a trace written by an older build. */
function orderedSteps(trace: TaskTrace | undefined): TraceStep[] {
  if (!trace) return TRACE_STEP_IDS.map((id: TraceStepId) => ({ id, status: "pending" }))
  const byId = new Map(trace.steps.map((step) => [step.id, step]))
  return TRACE_STEP_IDS.map((id) => byId.get(id) ?? { id, status: "pending" })
}
