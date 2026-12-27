import { useEffect, useMemo, useState } from "react"
import { useTranslation } from "react-i18next"
import {
  AlertCircle, CheckCircle2, ChevronDown, ChevronRight, Loader2, MinusCircle, X,
} from "lucide-react"
import {
  TRACE_STEP_IDS,
  TRACE_STEP_LABEL_KEYS,
  resolveSubStepLabel,
  traceElapsedMs,
  type TaskTrace,
  type TraceStep,
  type TraceStepId,
  type TraceStepStatus,
  type TraceSubStep,
} from "@/lib/task-trace"
import { useTaskTraceStore } from "@/stores/task-trace-store"
import { getFileName } from "@/lib/path-utils"
import { dedupTaskInfo, reviewRebuildItemCount, reviewRebuildProgress } from "@/lib/task-dock-rows"
import type { IngestTask } from "@/lib/ingest-queue"

/** Clock tick for the live elapsed time of a running trace. */
const TICK_MS = 250

/**
 * Format a duration as composite segmented units (design doc §3.2):
 *
 *   < 1 s   → "N ms"
 *   < 60 s  → "N s" (one decimal below 9.95 s)
 *   < 60 m  → "M m S s"
 *   < 24 h  → "H h M m S s"
 *   ≥ 24 h  → "D d H h M m S s"
 *
 * High-order segments are floored integers; the trailing seconds segment keeps
 * the established precision (one decimal under 10 s). Intermediate zero
 * segments are kept (`2 h 0 m 5.0 s`) so `tabular-nums` rows stay aligned.
 * Rounding the seconds up to 60 carries into the next minute/hour/day instead
 * of ever displaying "60 s" or "59 m 60 s".
 * Unit symbols are universal abbreviations and intentionally not localized.
 */
export function formatDuration(ms: number): string {
  const safeMs = Number.isFinite(ms) && ms > 0 ? ms : 0
  if (safeMs < 1_000) return `${Math.round(safeMs)} ms`
  const totalSec = safeMs / 1_000
  if (totalSec < 60) {
    const s = Math.round(totalSec)
    if (s >= 60) return "1 m 0 s"
    return `${totalSec < 9.95 ? totalSec.toFixed(1) : s} s`
  }
  // Same carry rule inside the composite segments: when the seconds would
  // round up to 60, roll the whole duration over before splitting it.
  const carry = Math.round(totalSec % 60) >= 60
  const total = carry ? Math.round(totalSec) : Math.floor(totalSec)
  const parts: string[] = []
  const d = Math.floor(total / 86_400)
  const h = Math.floor(total / 3_600) % 24
  const m = Math.floor(total / 60) % 60
  // Without a carry the trailing segment keeps its fractional precision; with
  // a carry the rolled-over seconds are already whole.
  const s = carry ? total % 60 : totalSec % 60
  if (d > 0) parts.push(`${d} d`)
  if (d > 0 || h > 0) parts.push(`${h} h`)
  if (d > 0 || h > 0 || m > 0) parts.push(`${m} m`)
  const sText = carry ? String(s) : s < 9.95 ? s.toFixed(1) : String(Math.round(s))
  parts.push(`${sText} s`)
  return parts.join(" ")
}

function StatusIcon({ status }: { status: TraceStepStatus }) {
  switch (status) {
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

  const isIngest = task.kind === "ingest"
  const dedupInfo = task.kind === "dedup-merge" ? dedupTaskInfo(task.payload) : null
  const rebuildProgress = task.kind === "review-rebuild" ? reviewRebuildProgress(task.result) : null
  const fileName = isIngest
    ? getFileName(task.sourcePath)
    : task.kind === "review-rebuild"
      ? t("activity.taskKinds.reviewRebuild", { count: reviewRebuildItemCount(task.payload) })
      : dedupInfo
        ? `${dedupInfo.slugs.join(", ")} → ${dedupInfo.canonicalSlug}`
        : t("activity.taskKinds.dedupMerge")
  const steps = useMemo(() => orderedSteps(trace), [trace])
  const totalMs = trace ? traceElapsedMs(trace, clock) : 0

  return (
    <section
      aria-label={t("activity.taskDetails.title")}
      className="flex max-h-[calc(100vh-2rem)] w-80 max-w-[calc(100vw-1.5rem)] flex-col overflow-hidden rounded-lg border bg-popover text-popover-foreground shadow-xl"
    >
      <header className="flex items-start gap-2 border-b bg-muted/40 px-3 py-2">
        <div className="min-w-0 flex-1">
          <div className="truncate text-xs font-medium" title={isIngest ? task.sourcePath : fileName}>{fileName}</div>
          <div className="mt-0.5 flex items-center gap-2 text-[10px] text-muted-foreground">
            <span>{t(`activity.taskStatus.${task.status}`, { defaultValue: task.status })}</span>
            {isIngest && (
              <span className="tabular-nums">
                {t("activity.taskDetails.totalDuration", { duration: formatDuration(totalMs) })}
              </span>
            )}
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
        {!isIngest ? (
          <div className="space-y-1.5 py-1 text-[11px]">
            {task.kind === "review-rebuild" ? (
              <>
                <div>{t("activity.taskKinds.reviewRebuild", { count: reviewRebuildItemCount(task.payload) })}</div>
                {rebuildProgress && (
                  <div className="text-muted-foreground">
                    {t("activity.taskKinds.rebuildProgress", rebuildProgress)}
                  </div>
                )}
              </>
            ) : dedupInfo ? (
              <div className="break-all">
                <code className="font-mono">{dedupInfo.slugs.join(", ")}</code>
                {" → "}
                <code className="font-mono">{dedupInfo.canonicalSlug}</code>
              </div>
            ) : (
              <div>{t("activity.taskKinds.dedupMerge")}</div>
            )}
          </div>
        ) : (
          <>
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
                  nowMs={clock}
                />
              ))}
            </ol>
          </>
        )}
      </div>
    </section>
  )
}

function TraceStepRow({
  step,
  index,
  active,
  nowMs,
}: {
  step: TraceStep
  index: number
  active: boolean
  /** Current `performance.now()` from the panel's live clock (running rows). */
  nowMs: number
}) {
  const { t } = useTranslation()
  const subSteps = step.subSteps ?? []
  const hasSubSteps = subSteps.length > 0
  const reasoning = step.reasoning?.trim() ?? ""
  const hasReasoning = reasoning.length > 0 && (step.id === "analyze" || step.id === "generate")
  // A running step with recorded sub-steps starts expanded so the live
  // progress is visible without an extra click; finished tasks open collapsed.
  const [open, setOpen] = useState(() => hasSubSteps && step.status === "running")

  // Re-expand when the step starts running (e.g. the panel was opened after
  // the write step had already begun). Manual collapsing is never overridden
  // because this only fires on status/sub-step changes.
  useEffect(() => {
    if (step.status === "running" && hasSubSteps) setOpen(true)
  }, [step.status, hasSubSteps])

  const expandable = hasSubSteps || hasReasoning
  const durationText =
    step.status === "skipped"
      ? t("activity.taskDetails.stepSkipped")
      : step.durationMs !== undefined
        ? formatDuration(step.durationMs)
        : step.status === "running" && step.startedAt !== undefined
          ? formatDuration(Math.max(0, nowMs - step.startedAt))
          : ""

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
        <StatusIcon status={step.status} />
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
          {durationText}
        </span>
        {expandable && (
          <button
            type="button"
            onClick={() => setOpen((current) => !current)}
            className="shrink-0 rounded p-0.5 text-muted-foreground hover:bg-accent hover:text-foreground"
            title={
              hasSubSteps
                ? t("activity.taskDetails.subSteps.title")
                : t("activity.taskDetails.reasoning")
            }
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
      {open && hasSubSteps && (
        <ol className="mt-1 ml-3 space-y-0.5 border-l border-border/60 pl-2">
          {subSteps.map((sub) => (
            <SubStepRow key={sub.id} sub={sub} nowMs={nowMs} />
          ))}
        </ol>
      )}
      {open && hasReasoning && (
        <div className="mt-1 ml-6 max-h-40 overflow-y-auto whitespace-pre-wrap break-words rounded border border-border/60 bg-muted/30 p-1.5 text-[10px] leading-relaxed text-muted-foreground">
          {reasoning}
        </div>
      )}
    </li>
  )
}

/**
 * One phase inside an expandable step (write step sub-steps): fixed phases
 * resolve their label through i18n; per-file entries interpolate the path.
 * A still-running sub-step shows its live elapsed time from `nowMs`.
 */
function SubStepRow({ sub, nowMs }: { sub: TraceSubStep; nowMs: number }) {
  const { t } = useTranslation()
  const label = resolveSubStepLabel(sub, (key, params) => t(key, params))

  const durationText =
    sub.durationMs !== undefined
      ? formatDuration(sub.durationMs)
      : sub.status === "running" && sub.startedAt !== undefined
        ? formatDuration(Math.max(0, nowMs - sub.startedAt))
        : ""

  return (
    <li>
      <div className="flex items-center gap-1.5">
        <StatusIcon status={sub.status} />
        <span
          className={`min-w-0 flex-1 truncate ${
            sub.status === "running" ? "font-medium text-foreground" : "text-muted-foreground"
          }`}
          title={label}
        >
          {label}
        </span>
        <span className="shrink-0 text-[10px] tabular-nums text-muted-foreground">
          {durationText}
        </span>
      </div>
      {sub.status === "failed" && sub.error && (
        <div className="mt-0.5 pl-4 whitespace-pre-wrap break-words text-[10px] text-destructive">
          {sub.error}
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
