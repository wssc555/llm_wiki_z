import { useState, useEffect, useRef, useCallback, useMemo } from "react"
import {
  ChevronUp, ChevronDown, Loader2, CheckCircle2, AlertCircle,
  FileText, Users, Lightbulb, BookOpen, GitMerge, BarChart3, HelpCircle, Layout,
  RotateCcw, X, Clock, TrendingUp, Target, Pause, Play,
  ArrowUp, ArrowDown, Trash2, CircleAlert,
} from "lucide-react"
import { useTranslation } from "react-i18next"
import { useAppDialog } from "@/stores/app-dialog-store"
import { useActivityStore, type ActivityItem } from "@/stores/activity-store"
import { useWikiStore } from "@/stores/wiki-store"
import { useFileSyncStore } from "@/stores/file-sync-store"
import { normalizePath, getFileName, isAbsolutePath } from "@/lib/path-utils"
import {
  getQueue,
  getQueueSummary,
  reingestTask,
  retryAllStoppedTasks,
  retryTasks,
  cancelTask,
  cancelTasks,
  cancelAllTasks,
  removeTask,
  removeTasks,
  hasActiveRun,
  retainQueuedSelection,
  movePendingTask,
  pauseProcessing,
  resumeProcessing,
  subscribeIngestQueue,
  MAX_RETRIES,
  type IngestTask,
} from "@/lib/ingest-queue"
import {
  ignoreFileChangeTask,
  rescanProjectFiles,
  retryFileChangeTask,
  type FileChangeTask,
} from "@/commands/file-sync"
import { inferWikiTypeFromPath, wikiTypeLabel } from "@/lib/wiki-page-types"
import { decideActivityAutoExpand } from "@/lib/activity-auto-expand"
import {
  canRestartSelected,
  dedupTaskInfo,
  dockBadgeCount,
  dockTailActivity,
  ingestProgressByTitle,
  isRestartableRow,
  rerunTitleKey,
  restartWithFeedback,
  retryCountdownSeconds,
  reviewRebuildItemCount,
  reviewRebuildProgress,
  showsDetailButton,
  showsRowRerun,
} from "@/lib/task-dock-rows"
import { Tooltip, TooltipContent, TooltipProvider, TooltipTrigger } from "@/components/ui/tooltip"
import { useTaskTraceStore } from "@/stores/task-trace-store"
import { TaskDetailPanel } from "./task-detail-panel"

const FILE_TYPE_ICONS: Record<string, typeof FileText> = {
  sources: BookOpen,
  entities: Users,
  concepts: Lightbulb,
  queries: HelpCircle,
  synthesis: GitMerge,
  comparisons: BarChart3,
  findings: TrendingUp,
  thesis: Target,
  methodology: BookOpen,
  overview: Layout,
}

const WIKI_TYPE_ICON_KEYS: Record<string, keyof typeof FILE_TYPE_ICONS> = {
  entity: "entities",
  concept: "concepts",
  source: "sources",
  query: "queries",
  synthesis: "synthesis",
  comparison: "comparisons",
  finding: "findings",
  thesis: "thesis",
  methodology: "methodology",
  overview: "overview",
}

const MAX_VISIBLE_QUEUE_TASKS = 300

function getFileTypeInfo(path: string): { icon: typeof FileText; typeKey: string } {
  const inferred = inferWikiTypeFromPath(path)
  if (inferred) {
    const directoryIcon = FILE_TYPE_ICONS[WIKI_TYPE_ICON_KEYS[inferred]]
    return { icon: directoryIcon ?? FileText, typeKey: inferred }
  }
  for (const [dir, icon] of Object.entries(FILE_TYPE_ICONS)) {
    if (path.includes(`/${dir}/`) || path.startsWith(`wiki/${dir}/`)) {
      return { icon, typeKey: dir.replace(/s$/, "") }
    }
  }
  if (path.includes("index.md")) return { icon: Layout, typeKey: "index" }
  if (path.includes("log.md")) return { icon: FileText, typeKey: "log" }
  return { icon: FileText, typeKey: "file" }
}

function formatCompletedAt(timestamp: number | undefined): string {
  if (!timestamp) return ""
  const date = new Date(timestamp)
  if (Number.isNaN(date.getTime())) return ""
  return date.toLocaleString()
}

/**
 * Global floating task dock (bottom-right of the viewport).
 *
 * Replaces the old left-sidebar `ActivityPanel`: mounted at the layout root so
 * it stays visible on every view (wiki, graph, sources, settings, chat), and
 * collapses to a small capsule so it does not fight the content underneath.
 * All queue/file-sync/activity logic is inherited from the panel it replaced.
 */
export function TaskDock() {
  const { t } = useTranslation()
  const appDialog = useAppDialog()
  const items = useActivityStore((s) => s.items)
  const clearDone = useActivityStore((s) => s.clearDone)
  const project = useWikiStore((s) => s.project)
  const fileSyncTasks = useFileSyncStore((s) => s.tasks)
  const setFileSyncTasks = useFileSyncStore((s) => s.setTasks)
  const fileSyncError = useFileSyncStore((s) => s.lastError)
  const [expanded, setExpanded] = useState(false)
  const [queueTasks, setQueueTasks] = useState<IngestTask[]>(() => [...getQueue()])
  const [selectedTaskIds, setSelectedTaskIds] = useState<Set<string>>(new Set())
  /** Highest work count already announced to the user (see decideActivityAutoExpand). */
  const seenWorkRef = useRef(0)
  /** Watermark captured at manual collapse; while set, progress never force-reopens. */
  const collapseLatchRef = useRef<number | null>(null)
  const prevRunningRef = useRef(0)
  /** Ticks once per second so backoff countdowns in the task list stay live. */
  const [nowTick, setNowTick] = useState(() => Date.now())
  /** Task whose detail panel is pinned open (null = closed). */
  const detailTaskId = useTaskTraceStore((s) => s.detailTaskId)
  const openDetail = useTaskTraceStore((s) => s.openDetail)
  const closeDetail = useTaskTraceStore((s) => s.closeDetail)

  /** Tail activity rows. Ingest entries are folded into their own queue row
   *  (inline progress, final state on the row), so they never render twice —
   *  and never leave a ghost record behind after finishing. */
  const dockItems = useMemo(() => dockTailActivity(items), [items])
  /** Progress text of running ingests, keyed by source file name (= activity
   *  title), so a QueueRow can render "Step 1/2 …" right under itself. */
  const ingestProgress = useMemo(() => ingestProgressByTitle(items), [items])

  // Lint/query running rows only — ingest runs surface via
  // queueSummary.processing (statusText / isActive / workCount), so counting
  // the folded ingest activities here would double-count every running task.
  const runningCount = dockItems.filter((i) => i.status === "running").length
  const hasItems = dockItems.length > 0

  // Queue changes are pushed by the queue module. Avoid cloning and rendering
  // the entire queue every second while large imports are idle. The snapshot
  // includes done rows — they stay in the queue so finished tasks keep their
  // enqueue slot in the list.
  useEffect(() => {
    return subscribeIngestQueue((tasks) => {
      setQueueTasks([...tasks])
    })
  }, [])

  useEffect(() => {
    // Done rows are not selectable (no checkbox), so prune any stale ids.
    const available = new Set(
      queueTasks.filter((task) => task.status !== "done").map((task) => task.id),
    )
    setSelectedTaskIds((current) => {
      const next = new Set([...current].filter((id) => available.has(id)))
      return next.size === current.size ? current : next
    })
  }, [queueTasks])

  // Traces are session-scoped like the queue rows: drop the ones whose task is
  // gone (removed / cancelled+deleted) and auto-close a panel pointing at it.
  useEffect(() => {
    useTaskTraceStore.getState().retainTasks(new Set(queueTasks.map((task) => task.id)))
  }, [queueTasks])

  const queueSummary = getQueueSummary()
  /** Rows the user can batch-select: everything except finished (done) rows. */
  const selectableTasks = useMemo(
    () => queueTasks.filter((task) => task.status !== "done"),
    [queueTasks],
  )
  const hasQueue = queueSummary.total > 0
  const shouldResumeQueue = queueSummary.userPaused || queueSummary.blockedOnLlmConfig
  /** Rows the "restart stopped" button can revive: failed/cancelled rows plus
   *  pending rows still showing the stale "LLM not configured" banner — the
   *  latter read as stopped by users even though the scheduler counts them
   *  as queued. Without this the button disappears exactly when a restored
   *  queue is full of stale-banner rows, making the restart look broken. */
  const restartableCount = queueTasks.filter(isRestartableRow).length
  /**
   * Batch "restart selected" is offered only for a selection made entirely of
   * stopped tasks (需求 4) — see canRestartSelected for why `every`. Pending
   * rows with the stale "LLM not configured" banner count as stopped too:
   * the restart action clears the banner and lets the scheduler pick them up.
   */
  const selectedRows = useMemo(
    () => selectableTasks
      .filter((task) => selectedTaskIds.has(task.id))
      .map((task) => ({ status: task.status, error: task.error })),
    [selectableTasks, selectedTaskIds],
  )
  const showRestartSelected = canRestartSelected(selectedRows)
  const showRemoveSelected = useMemo(
    () => queueTasks.some((task) => selectedTaskIds.has(task.id) && isRemovable(task)),
    [queueTasks, selectedTaskIds],
  )
  /** Task the detail panel is pinned to (undefined once it left the queue). */
  const detailTask = useMemo(
    () => (detailTaskId ? queueTasks.find((task) => task.id === detailTaskId) : undefined),
    [detailTaskId, queueTasks],
  )
  const hasFileSync = fileSyncTasks.length > 0 || Boolean(fileSyncError)
  const fileSyncPending = fileSyncTasks.filter((t) => t.status === "pending").length
  const fileSyncProcessing = fileSyncTasks.filter((t) => t.status === "processing").length
  const fileSyncFailed = fileSyncTasks.filter((t) => t.status === "failed").length
  /** Unfinished work the dock tracks: pending/processing queue tasks + file-sync backlog.
   *  Deliberately excludes retained failed/cancelled queue tasks — otherwise a single
   *  failed ingest keeps workCount > 0 forever and the auto-expand "all drained" reset
   *  (see decideActivityAutoExpand) can never fire, so later smaller batches never
   *  auto-expand. Failed file-sync tasks stay in fileSyncTasks until retried/ignored,
   *  so they still count as outstanding work here. */
  const workCount =
    queueSummary.pending + queueSummary.processing + fileSyncTasks.length + (fileSyncError ? 1 : 0)

  /** Capsule badge: only unfinished work drives it. Failed tasks must be seen
   *  by expanding, otherwise a dead queue would look busy forever. */
  const badgeCount = dockBadgeCount(queueSummary)

  const hasBackoffTask = useMemo(
    () => expanded && queueTasks.some((task) => task.status === "pending" && task.retryAt),
    [expanded, queueTasks],
  )

  // Countdown for "retry in Ns" labels — only while the panel is open.
  useEffect(() => {
    if (!hasBackoffTask) return
    const timer = setInterval(() => setNowTick(Date.now()), 1000)
    return () => clearInterval(timer)
  }, [hasBackoffTask])

  // All hooks must be before any conditional return.
  // reingestTask / cancelTask / cancelAllTasks all operate on the currently
  // active project implicitly (via module-scoped state in ingest-queue.ts)
  // — they take NO projectPath argument. An earlier version passed one in
  // and the extra arg silently became "taskId", making retry a no-op for
  // every failed task. Keep this minimal.
  /**
   * Unified rerun button (design doc 需求 3). `done` rows are destructive —
   * the confirm dialog states that the wiki pages + vectors written for this
   * source are deleted and the document is extracted again; stopped rows just
   * rejoin the queue.
   */
  const handleIngestRerun = useCallback(async (taskId: string) => {
    if (!project) return
    const task = queueTasks.find((candidate) => candidate.id === taskId)
    if (!task || task.kind !== "ingest") return
    if (task.status === "done") {
      const confirmed = await appDialog.confirm({
        title: t("activity.rerunDoneConfirmTitle"),
        message: t("activity.rerunDoneConfirm", { name: getFileName(task.sourcePath) }),
        confirmLabel: t("activity.rerun"),
        variant: "destructive",
      })
      if (!confirmed) return
    }
    try {
      const requeued = await reingestTask(taskId)
      if (!requeued) return
      setQueueTasks([...getQueue()])
      // Done rows wipe derived pages/vectors first; every view that renders
      // wiki content or source status has to reload from disk afterwards.
      if (task.status === "done") useWikiStore.getState().bumpDataVersion()
    } catch (err) {
      console.error("[task-dock] failed to rerun ingest task:", err)
      await appDialog.alert({
        message: t("activity.rerunFailed", {
          error: err instanceof Error ? err.message : String(err),
        }),
      })
    }
  }, [appDialog, project, queueTasks, t])

  const reportQueueFailure = useCallback((error: unknown) => {
    void appDialog.alert({ message: error instanceof Error ? error.message : String(error) })
  }, [appDialog])
  const handleRetryAllFailed = useCallback(() => {
    if (!project) return
    void restartWithFeedback({
      restart: retryAllStoppedTasks,
      blockedOnLlmConfig: () => getQueueSummary().blockedOnLlmConfig,
      scope: "all",
      alert: (message) => appDialog.alert({ message }),
      t,
    }).then(() => setQueueTasks([...getQueue()]))
      .catch((err) => {
        console.error("[task-dock] failed to retry failed ingest tasks:", err)
        reportQueueFailure(err)
      })
  }, [appDialog, project, reportQueueFailure, t])

  const handleRetrySelected = useCallback(() => {
    if (!project) return
    void restartWithFeedback({
      restart: () => retryTasks([...selectedTaskIds]),
      blockedOnLlmConfig: () => getQueueSummary().blockedOnLlmConfig,
      scope: "selected",
      alert: (message) => appDialog.alert({ message }),
      t,
    }).then(() => {
      setSelectedTaskIds(new Set())
      setQueueTasks([...getQueue()])
    }).catch(reportQueueFailure)
  }, [appDialog, project, reportQueueFailure, selectedTaskIds, t])

  const handleCancelSelected = useCallback(() => {
    if (!project) return
    void cancelTasks([...selectedTaskIds]).then(() => {
      setSelectedTaskIds(new Set())
      setQueueTasks([...getQueue()])
    }).catch(reportQueueFailure)
  }, [project, reportQueueFailure, selectedTaskIds])

  const syncAfterRemoval = useCallback(() => {
    const remaining = [...getQueue()]
    setSelectedTaskIds((current) => retainQueuedSelection(current, remaining))
    setQueueTasks(remaining)
  }, [])

  const handleRemoveSelected = useCallback(async () => {
    if (!project) return
    const removable = queueTasks.filter(
      (task) => selectedTaskIds.has(task.id) && isRemovable(task),
    )
    if (removable.length === 0) return
    if (!(await appDialog.confirm({
      message: t("activity.removeSelectedConfirm", { count: removable.length }),
      variant: "destructive",
    }))) return
    try {
      await removeTasks(removable.map((task) => task.id))
      syncAfterRemoval()
    } catch (error) { reportQueueFailure(error) }
  }, [appDialog, project, queueTasks, reportQueueFailure, selectedTaskIds, syncAfterRemoval, t])

  const handleMoveTask = useCallback((taskId: string, direction: "up" | "down") => {
    void movePendingTask(taskId, direction).then(() => setQueueTasks([...getQueue()])).catch(reportQueueFailure)
  }, [reportQueueFailure])

  const toggleTaskSelection = useCallback((taskId: string) => {
    setSelectedTaskIds((current) => {
      const next = new Set(current)
      if (next.has(taskId)) next.delete(taskId)
      else next.add(taskId)
      return next
    })
  }, [])

  const handleIngestCancel = useCallback((taskId: string) => {
    if (!project) return
    void cancelTask(taskId).catch(reportQueueFailure)
  }, [project, reportQueueFailure])

  const handleIngestRemove = useCallback((taskId: string) => {
    if (!project) return
    void removeTask(taskId).then(syncAfterRemoval).catch(reportQueueFailure)
  }, [project, reportQueueFailure, syncAfterRemoval])

  const handleCancelAll = useCallback(async () => {
    if (!project) return
    const activeCount = queueSummary.pending + queueSummary.processing
    if (activeCount === 0) return
    if (!(await appDialog.confirm({
      message: t("activity.cancelAllConfirm", { count: activeCount }),
      variant: "destructive",
    }))) return
    void cancelAllTasks().catch(reportQueueFailure)
  }, [appDialog, project, queueSummary.pending, queueSummary.processing, reportQueueFailure, t])

  const handleTogglePause = useCallback(() => {
    if (!project) return
    if (shouldResumeQueue) {
      resumeProcessing()
    } else {
      pauseProcessing()
    }
  }, [project, shouldResumeQueue])

  const handleFileSyncRescan = useCallback(() => {
    if (!project) return
    rescanProjectFiles(project.id, normalizePath(project.path), useWikiStore.getState().sourceWatchConfig)
      .then((result) => {
        setFileSyncTasks(result.queue.tasks)
        useFileSyncStore.getState().setLastError(null)
      })
      .catch((err) => useFileSyncStore.getState().setLastError(String(err)))
  }, [project, setFileSyncTasks])

  const handleFileSyncRetry = useCallback((taskId: string) => {
    if (!project) return
    retryFileChangeTask(project.id, normalizePath(project.path), taskId)
      .then((queue) => {
        setFileSyncTasks(queue.tasks)
        useFileSyncStore.getState().setLastError(null)
      })
      .catch((err) => useFileSyncStore.getState().setLastError(String(err)))
  }, [project, setFileSyncTasks])

  const handleFileSyncIgnore = useCallback((taskId: string) => {
    if (!project) return
    ignoreFileChangeTask(project.id, normalizePath(project.path), taskId)
      .then((queue) => {
        setFileSyncTasks(queue.tasks)
        useFileSyncStore.getState().setLastError(null)
      })
      .catch((err) => useFileSyncStore.getState().setLastError(String(err)))
  }, [project, setFileSyncTasks])

  // Auto-expand ONLY on genuinely new work. The old logic
  // (`hasQueue && !expanded → setExpanded(true)`) re-fired on every queue
  // tick while extraction ran, instantly overriding the manual collapse —
  // the chevron could never close the panel mid-extraction. Now a manual
  // collapse arms a latch (see decideActivityAutoExpand) that suppresses
  // reopen for already-seen work until new tasks arrive or all work drains.
  useEffect(() => {
    const decision = decideActivityAutoExpand({
      workCount,
      runningCount,
      prevRunning: prevRunningRef.current,
      seenWork: seenWorkRef.current,
      collapseLatch: collapseLatchRef.current,
      expanded,
    })
    seenWorkRef.current = decision.seenWork
    collapseLatchRef.current = decision.collapseLatch
    prevRunningRef.current = decision.prevRunning
    if (decision.expand) setExpanded(true)
  }, [runningCount, expanded, workCount])

  const handleToggleExpanded = useCallback(() => {
    if (expanded) {
      // Manual collapse: latch at the current work count so ongoing
      // progress (task transitions, new run starts) stays collapsed.
      collapseLatchRef.current = workCount
      seenWorkRef.current = workCount
      setExpanded(false)
    } else {
      collapseLatchRef.current = null
      setExpanded(true)
      setNowTick(Date.now())
    }
  }, [expanded, workCount])

  const workerOffline = queueSummary.workerOnline === false || queueSummary.workerUnavailable || queueSummary.inboxCorrupt
  if (!hasItems && !hasQueue && !hasFileSync && !workerOffline) return null

  const latestItem = dockItems[0]

  // Build status text
  let statusText = ""
  if (queueSummary.processing > 0 || queueSummary.pending > 0) {
    const done = queueSummary.completed + queueSummary.failed + queueSummary.cancelled
    statusText = t("activity.dock.status.queue", { done, total: queueSummary.total })
    if (queueSummary.failed > 0) {
      statusText += ` ${t("activity.dock.status.queueFailed", { count: queueSummary.failed })}`
    }
  } else if (runningCount > 0) {
    statusText = t("activity.dock.status.processing", { title: latestItem?.title ?? "..." })
  } else if (queueSummary.failed > 0 || queueSummary.cancelled > 0) {
    statusText = t("activity.stoppedCount", {
      failed: queueSummary.failed,
      cancelled: queueSummary.cancelled,
    })
  } else if (fileSyncProcessing > 0 || fileSyncPending > 0) {
    statusText = t("activity.dock.status.fileSyncPending", {
      count: fileSyncProcessing + fileSyncPending,
    })
  } else if (fileSyncFailed > 0) {
    statusText = t("activity.dock.status.fileSyncFailed", { count: fileSyncFailed })
  } else if (fileSyncError) {
    statusText = t("activity.dock.status.fileSyncError")
  } else {
    statusText = t("activity.dock.status.done", {
      title: latestItem?.title ?? t("activity.dock.status.allComplete"),
    })
  }

  const isActive = runningCount > 0 || queueSummary.processing > 0 || queueSummary.pending > 0 || fileSyncProcessing > 0 || fileSyncPending > 0
  // Enqueue order, no status grouping: a finished task keeps the slot where
  // it was added and just flips to a green check + "done" tag. Done rows live
  // inside the queue snapshot, so array order needs no merge or sort.
  const visibleQueueTasks = queueTasks.slice(0, MAX_VISIBLE_QUEUE_TASKS)

  return (
    <TooltipProvider delay={300}>
      <div className="fixed right-3 bottom-3 z-40 flex max-w-[calc(100vw-1.5rem)] flex-col items-end">
        {workerOffline && (
          <div role="status" className="mb-2 max-w-80 rounded-lg border border-amber-500/40 bg-popover px-3 py-2 text-xs text-amber-600 shadow-lg">
            {queueSummary.inboxCorrupt
              ? t("activity.workerInboxCorrupt", { defaultValue: "Background ingest is blocked by a damaged command inbox." })
              : t("activity.workerOffline", { defaultValue: "Background ingest worker is offline. Accepted tasks will wait for it to reconnect." })}
          </div>
        )}
        {/* Detail panel floats to the LEFT of the dock (需求 1 / A1): anchored
            to this container instead of the viewport so it tracks the dock's
            real width and never covers the queue rows. */}
        {detailTask && (
          <div className="absolute right-[calc(100%+0.5rem)] bottom-0 z-50">
            <TaskDetailPanel key={detailTask.id} task={detailTask} onClose={closeDetail} />
          </div>
        )}
        {expanded ? (
          <section
            aria-label={t("activity.ingestQueue")}
            className="flex w-80 max-w-[calc(100vw-1.5rem)] flex-col overflow-hidden rounded-lg border bg-popover text-popover-foreground shadow-xl"
          >
            <button
              onClick={handleToggleExpanded}
              className="flex w-full items-center gap-2 border-b bg-muted/40 px-3 py-2 text-xs text-muted-foreground hover:bg-accent/50"
              title={t("activity.dock.collapse")}
            >
              {isActive ? (
                <Loader2 className="h-3 w-3 animate-spin shrink-0" />
              ) : queueSummary.failed > 0 || fileSyncFailed > 0 || fileSyncError ? (
                <AlertCircle className="h-3 w-3 shrink-0 text-destructive" />
              ) : (
                <CheckCircle2 className="h-3 w-3 shrink-0 text-emerald-500" />
              )}
              <span className="flex-1 truncate text-left font-medium">{statusText}</span>
              <ChevronDown className="h-3 w-3 shrink-0" />
            </button>

            <div
              className="overflow-y-auto"
              style={{ maxHeight: "calc(100vh * 5/6)" }}
            >
              {/* Queue progress bar */}
              {hasQueue && (queueSummary.processing > 0 || queueSummary.pending > 0) && (
                <div className="px-3 py-1.5 border-b border-border/50">
                  <div className="flex items-center justify-between text-[10px] text-muted-foreground mb-1 gap-2">
                    <span>
                      {queueSummary.paused && queueSummary.processing === 0
                        ? t("activity.ingestQueuePaused")
                        : t("activity.ingestQueue")}
                    </span>
                    <span className="flex-1 text-right">
                      {t("activity.queueCompleteCount", {
                        done: queueSummary.completed + queueSummary.failed + queueSummary.cancelled,
                        total: queueSummary.total,
                      })}
                    </span>
                    {(queueSummary.processing > 0 || queueSummary.pending > 0 || queueSummary.paused) && (
                      <button
                        onClick={handleTogglePause}
                        className="flex items-center gap-0.5 rounded px-1.5 py-0.5 text-[10px] hover:bg-accent hover:text-foreground"
                        title={
                          shouldResumeQueue
                            ? t("activity.resumeQueueTitle")
                            : t("activity.pauseQueueTitle")
                        }
                      >
                        {shouldResumeQueue
                          ? <Play className="h-2.5 w-2.5" />
                          : <Pause className="h-2.5 w-2.5" />}
                        {shouldResumeQueue
                          ? t("activity.resumeQueue")
                          : t("activity.pauseQueue")}
                      </button>
                    )}
                    {queueSummary.pending + queueSummary.processing >= 2 && (
                      <button
                        onClick={handleCancelAll}
                        className="rounded px-1.5 py-0.5 text-[10px] text-destructive hover:bg-destructive/10"
                        title={t("activity.cancelAllTitle")}
                      >
                        {t("activity.cancelAll")}
                      </button>
                    )}
                    {restartableCount > 0 && (
                      <button
                        onClick={handleRetryAllFailed}
                        className="rounded px-1.5 py-0.5 text-[10px] hover:bg-accent hover:text-foreground"
                        title={t("activity.retryFailedTitle")}
                      >
                        {t("activity.retryFailed")}
                      </button>
                    )}
                  </div>
                  <div className="h-1.5 rounded-full bg-muted overflow-hidden">
                    <div
                      className="h-full rounded-full bg-primary transition-all"
                      style={{ width: `${((queueSummary.completed + queueSummary.failed + queueSummary.cancelled) / Math.max(queueSummary.total, 1)) * 100}%` }}
                    />
                  </div>
                </div>
              )}

              {hasQueue && queueSummary.processing === 0 && queueSummary.pending === 0 && restartableCount > 0 && (
                <div className="px-3 py-1.5 border-b border-border/50">
                  <div className="flex items-center justify-between text-[10px] text-muted-foreground gap-2">
                    <span>{t("activity.ingestQueue")}</span>
                    <span className="flex-1 text-right">
                      {t("activity.stoppedCount", {
                        failed: queueSummary.failed,
                        cancelled: queueSummary.cancelled,
                      })}
                    </span>
                    <button
                      onClick={handleRetryAllFailed}
                      className="rounded px-1.5 py-0.5 text-[10px] hover:bg-accent hover:text-foreground"
                      title={t("activity.retryFailedTitle")}
                    >
                      {t("activity.retryFailed")}
                    </button>
                  </div>
                </div>
              )}

              {/* Batch selection bar — hidden entirely when only done rows
                  remain: they have no checkbox and must not count toward
                  "all selected". */}
              {selectableTasks.length > 0 && (
                <div className="flex items-center gap-1 border-b border-border/50 px-3 py-1.5 text-[10px]">
                  <button
                    onClick={() => setSelectedTaskIds(
                      selectedTaskIds.size === selectableTasks.length
                        ? new Set()
                        : new Set(selectableTasks.map((task) => task.id)),
                    )}
                    className="rounded px-1.5 py-0.5 hover:bg-accent"
                  >
                    {selectedTaskIds.size === selectableTasks.length
                      ? t("activity.clearSelection")
                      : t("activity.selectAll")}
                  </button>
                  <span className="flex-1 text-muted-foreground">
                    {t("activity.selectedCount", { count: selectedTaskIds.size })}
                  </span>
                  {selectedTaskIds.size > 0 && (
                    <>
                      {showRestartSelected && (
                        <button onClick={handleRetrySelected} className="rounded px-1.5 py-0.5 hover:bg-accent">
                          {t("activity.restartSelected")}
                        </button>
                      )}
                      <button
                        onClick={handleCancelSelected}
                        className="rounded px-1.5 py-0.5 text-destructive hover:bg-destructive/10"
                      >
                        {t("activity.cancelSelected")}
                      </button>
                      {showRemoveSelected && (
                        <button
                          onClick={handleRemoveSelected}
                          className="rounded px-1.5 py-0.5 text-destructive hover:bg-destructive/10"
                        >
                          {t("common.remove")}
                        </button>
                      )}
                    </>
                  )}
                </div>
              )}

              {/* File sync */}
              {hasFileSync && (
                <div className="border-b border-border/50 px-3 py-1.5">
                  <div className="mb-1 flex items-center justify-between gap-2 text-[10px] text-muted-foreground">
                    <span>{t("activity.fileSync")}</span>
                    <button
                      onClick={handleFileSyncRescan}
                      className="rounded px-1.5 py-0.5 text-[10px] hover:bg-accent hover:text-foreground"
                      title={t("activity.rescanTitle")}
                    >
                      {t("activity.rescan")}
                    </button>
                  </div>
                  {fileSyncError && (
                    <div className="mb-1 truncate text-[10px] text-destructive">{fileSyncError}</div>
                  )}
                  {fileSyncTasks.map((task) => (
                    <FileSyncRow
                      key={task.id}
                      task={task}
                      onRetry={handleFileSyncRetry}
                      onIgnore={handleFileSyncIgnore}
                    />
                  ))}
                </div>
              )}

              {/* Queue tasks, in enqueue order */}
              {visibleQueueTasks.map((task) => (
                <QueueRow
                  key={task.id}
                  task={task}
                  now={nowTick}
                  selected={selectedTaskIds.has(task.id)}
                  progressDetail={
                    task.kind === "ingest" && task.status === "processing"
                      ? ingestProgress.get(getFileName(task.sourcePath))
                      : undefined
                  }
                  onSelect={toggleTaskSelection}
                  onRerun={handleIngestRerun}
                  onCancel={handleIngestCancel}
                  onRemove={handleIngestRemove}
                  onMove={handleMoveTask}
                  onOpenDetail={openDetail}
                />
              ))}
              {queueTasks.length > visibleQueueTasks.length && (
                <div className="border-b border-border/50 px-3 py-2 text-center text-[10px] text-muted-foreground">
                  {t("activity.moreTasks", { count: queueTasks.length - visibleQueueTasks.length })}
                </div>
              )}

              {/* Activity items — lint/query only: ingest entries live inline
                  in their queue row above, so rendering them here would show
                  the same task twice and leave a finished ghost behind. */}
              {dockItems.map((item) => (
                <ActivityRow key={item.id} item={item} />
              ))}
              {dockItems.some((i) => i.status !== "running") && (
                <button
                  onClick={clearDone}
                  className="w-full px-3 py-1 text-center text-[10px] text-muted-foreground hover:underline"
                >
                  {t("activity.clearCompleted")}
                </button>
              )}
            </div>
          </section>
        ) : (
          <button
            onClick={handleToggleExpanded}
            title={t("activity.dock.expand")}
            aria-label={t("activity.dock.expand")}
            className="flex items-center gap-1.5 rounded-full border bg-popover px-3 py-1.5 text-xs text-muted-foreground shadow-lg transition-colors hover:bg-accent hover:text-foreground"
          >
            {badgeCount > 0 ? (
              <>
                <Loader2 className="h-3 w-3 animate-spin" />
                <span className="font-medium">
                  {t("activity.dock.queueBadge", { count: badgeCount })}
                </span>
              </>
            ) : (
              <ChevronUp className="h-3.5 w-3.5" />
            )}
          </button>
        )}
      </div>
    </TooltipProvider>
  )
}

/** Stopped ingest row whose run has already released the worker slot. */
function isRemovable(task: IngestTask): boolean {
  return task.kind === "ingest"
    && (task.status === "failed" || task.status === "cancelled")
    && !hasActiveRun(task.id)
}

/** Groups written files by wiki type, preserving first-seen order. */
function groupFilesByType(
  files: readonly string[],
): Array<{ typeKey: string; icon: typeof FileText; files: { path: string; name: string }[] }> {
  const groups = new Map<string, { icon: typeof FileText; files: { path: string; name: string }[] }>()
  for (const filePath of files) {
    const { icon, typeKey } = getFileTypeInfo(filePath)
    const group = groups.get(typeKey) ?? { icon, files: [] }
    group.files.push({ path: filePath, name: getFileName(filePath) })
    groups.set(typeKey, group)
  }
  return [...groups].map(([typeKey, group]) => ({ typeKey, ...group }))
}

function QueueDetailsTooltip({ task }: { task: IngestTask }) {
  const { t } = useTranslation()
  const isIngest = task.kind === "ingest"
  const fileName = getFileName(task.sourcePath)
  const writtenFiles = task.writtenFiles ?? []
  const groups = groupFilesByType(writtenFiles)
  const rebuildCount = reviewRebuildItemCount(task.payload)
  const rebuildProgress = reviewRebuildProgress(task.result)
  const dedupInfo = dedupTaskInfo(task.payload)
  const title = isIngest
    ? fileName
    : task.kind === "review-rebuild"
      ? t("activity.taskKinds.reviewRebuild", { count: rebuildCount })
      : t("activity.taskKinds.dedupMerge")

  return (
    <Tooltip>
      <TooltipTrigger className="min-w-0 max-w-full truncate text-left font-medium hover:underline decoration-dotted underline-offset-2">
        {title}
      </TooltipTrigger>
      <TooltipContent side="left" align="start" className="max-w-md whitespace-normal leading-relaxed">
        <div className="flex flex-col gap-1 text-left">
          <div className="font-medium">{title}</div>
          {isIngest ? (
            <div>
              <span className="opacity-70">{t("activity.taskDetails.source")}: </span>
              <span className="break-all">{task.sourcePath}</span>
              {task.folderContext && (
                <span className="opacity-70"> ({task.folderContext})</span>
              )}
            </div>
          ) : task.kind === "review-rebuild" ? (
            rebuildProgress ? (
              <div>{t("activity.taskKinds.rebuildProgress", rebuildProgress)}</div>
            ) : null
          ) : dedupInfo ? (
            <div className="break-all">
              <code className="font-mono">{dedupInfo.slugs.join(", ")}</code>
              {" → "}
              <code className="font-mono">{dedupInfo.canonicalSlug}</code>
            </div>
          ) : null}
          {groups.length > 0 && (
            <div>
              <div className="opacity-70">{t("activity.taskDetails.writtenFiles")}:</div>
              {groups.map((group) => (
                <div key={group.typeKey} className="mt-0.5">
                  <div className="flex items-center gap-1 font-medium">
                    <group.icon className="h-3 w-3 shrink-0" />
                    {t(`activity.fileTypes.${group.typeKey}`, {
                      defaultValue: wikiTypeLabel(group.typeKey),
                    })}
                  </div>
                  {group.files.map((file) => (
                    <div key={file.path} className="pl-4 break-all">{file.name}</div>
                  ))}
                </div>
              ))}
            </div>
          )}
          {task.completedAt && (
            <div>
              <span className="opacity-70">{t("activity.taskDetails.completedAt")}: </span>
              <span>{formatCompletedAt(task.completedAt)}</span>
            </div>
          )}
        </div>
      </TooltipContent>
    </Tooltip>
  )
}

function QueueRow({ task, now, selected, progressDetail, onSelect, onRerun, onCancel, onRemove, onMove, onOpenDetail }: {
  task: IngestTask
  /** Ticking clock so the backoff countdown re-renders every second. */
  now: number
  selected: boolean
  /** "Step 1/2: …" text of the matching running ingest activity, if any. */
  progressDetail?: string
  onSelect: (id: string) => void
  onRerun: (id: string) => void
  onCancel: (id: string) => void
  onRemove: (id: string) => void
  onMove: (id: string, direction: "up" | "down") => void
  onOpenDetail: (id: string) => void
}) {
  const { t } = useTranslation()
  const isIngest = task.kind === "ingest"
  const dedupInfo = task.kind === "dedup-merge" ? dedupTaskInfo(task.payload) : null
  const fileName = isIngest
    ? getFileName(task.sourcePath)
    : task.kind === "review-rebuild"
      ? t("activity.taskKinds.reviewRebuild", { count: reviewRebuildItemCount(task.payload) })
      : dedupInfo
        ? `${dedupInfo.slugs.join(", ")} → ${dedupInfo.canonicalSlug}`
        : t("activity.taskKinds.dedupMerge")
  const rebuildProgress = task.kind === "review-rebuild" ? reviewRebuildProgress(task.result) : null
  const isDone = task.status === "done"
  const retryInSeconds = task.status === "pending"
    ? retryCountdownSeconds(task.retryAt, now)
    : null

  return (
    <div className={isDone
      ? "px-3 py-2 text-xs border-b border-border/50 bg-emerald-500/5"
      : "px-3 py-2 text-xs border-b border-border/50"}>
      <div className="flex items-center gap-2">
        {/* Done rows are not selectable — a finished task cannot be restarted
            or cancelled, and including it in a batch selection would poison
            the "all selected" check. Placeholder keeps the column aligned. */}
        {!isDone ? (
          <input
            type="checkbox"
            checked={selected}
            onChange={() => onSelect(task.id)}
            aria-label={t("activity.selectTask", { name: fileName })}
            className="h-3.5 w-3.5 shrink-0"
          />
        ) : (
          <span className="h-3.5 w-3.5 shrink-0" aria-hidden="true" />
        )}
        <div className="shrink-0">
          {task.status === "processing" && <Loader2 className="h-3 w-3 animate-spin text-primary" />}
          {task.status === "pending" && <Clock className="h-3 w-3 text-muted-foreground" />}
          {task.status === "failed" && <AlertCircle className="h-3 w-3 text-destructive" />}
          {task.status === "cancelled" && <X className="h-3 w-3 text-muted-foreground" />}
          {isDone && <CheckCircle2 className="h-3 w-3 text-emerald-500" />}
        </div>
        <div className="min-w-0 flex-1">
          <div className="flex min-w-0 items-center gap-1.5">
            {/* Hover details are only offered for finished tasks — the queue
                entry is gone from disk by then, so the session-scoped
                writtenFiles/completedAt snapshot is the only source. */}
            {isDone
              ? <QueueDetailsTooltip task={task} />
              : <div className="min-w-0 truncate font-medium">{fileName}</div>}
            {isDone && (
              <span className="shrink-0 rounded bg-emerald-500/15 px-1 text-[10px] text-emerald-600">
                {t("activity.taskDone")}
              </span>
            )}
          </div>
          {isIngest && task.folderContext && (
            <div className="text-[10px] text-muted-foreground/70 truncate">{task.folderContext}</div>
          )}
          {rebuildProgress && (
            <div className="text-[10px] text-muted-foreground/70 truncate">
              {t("activity.taskKinds.rebuildProgress", rebuildProgress)}
            </div>
          )}
          {/* Live step text of the running ingest — the activity entry that
              used to show this in the dock tail is filtered out. */}
          {progressDetail && (
            <div className="text-[10px] text-muted-foreground mt-0.5 truncate">{progressDetail}</div>
          )}
          {/* Full error log under the task row — never truncated, so a failed
              LLM request's message (status code + response body) stays
              readable. Covers both the failed row and a retry-waiting one. */}
          {task.status !== "done" && task.error && (
            <div className="text-[10px] text-destructive mt-0.5 whitespace-pre-wrap break-words">{task.error}</div>
          )}
          {retryInSeconds !== null && (
            <div className="text-[10px] text-destructive mt-0.5">
              {t("activity.retryCountdown", {
                seconds: retryInSeconds,
                attempt: task.retryCount,
                max: MAX_RETRIES,
              })}
            </div>
          )}
        </div>
        <div className="flex items-center gap-1 shrink-0">
          {/* Rerun is offered on finished rows only (需求 3): a queued or
              running task cannot be re-enqueued, so the greyed-out placeholder
              was dead UI. Stopped rows are restarted from the batch bar. */}
          {isIngest && showsRowRerun(task.status) && (
            <button
              onClick={() => onRerun(task.id)}
              className="p-0.5 rounded text-muted-foreground hover:bg-accent hover:text-foreground"
              title={t(rerunTitleKey(task.status))}
              aria-label={t(rerunTitleKey(task.status))}
            >
              <RotateCcw className="h-3 w-3" />
            </button>
          )}
          {isRemovable(task) && (
            <button
              onClick={() => onRemove(task.id)}
              className="p-0.5 rounded hover:bg-destructive/20 text-muted-foreground hover:text-destructive"
              title={t("common.remove")}
            >
              <Trash2 className="h-3 w-3" />
            </button>
          )}
          {isIngest && task.status === "pending" && (
            <>
              <button onClick={() => onMove(task.id, "up")} className="rounded p-0.5 text-muted-foreground hover:bg-accent" title={t("activity.moveUp")}>
                <ArrowUp className="h-3 w-3" />
              </button>
              <button onClick={() => onMove(task.id, "down")} className="rounded p-0.5 text-muted-foreground hover:bg-accent" title={t("activity.moveDown")}>
                <ArrowDown className="h-3 w-3" />
              </button>
            </>
          )}
          {(task.status === "pending" || task.status === "processing") && (
            <button
              onClick={() => onCancel(task.id)}
              className="p-0.5 rounded hover:bg-destructive/20 text-muted-foreground hover:text-destructive"
              title={t("common.cancel")}
            >
              <X className="h-3 w-3" />
            </button>
          )}
          {/* Detail button exists only while the task is running (需求 2):
              it opens the live chain panel to the left of the dock. */}
          {showsDetailButton(task.status) && (
            <button
              onClick={() => onOpenDetail(task.id)}
              className="p-0.5 rounded text-muted-foreground hover:bg-accent hover:text-foreground"
              title={t("activity.taskDetails.title")}
              aria-label={t("activity.taskDetails.title")}
            >
              <CircleAlert className="h-3 w-3" />
            </button>
          )}
        </div>
      </div>
    </div>
  )
}

function FileSyncRow({ task, onRetry, onIgnore }: { task: FileChangeTask; onRetry: (id: string) => void; onIgnore: (id: string) => void }) {
  const { t } = useTranslation()
  const fileName = getFileName(task.path)
  const kindLabel = t(`activity.changeKinds.${task.kind}`, { defaultValue: task.kind })

  return (
    <div className="py-1.5 text-xs">
      <div className="flex items-center gap-2">
        <div className="shrink-0">
          {task.status === "processing" && <Loader2 className="h-3 w-3 animate-spin text-primary" />}
          {task.status === "pending" && <Clock className="h-3 w-3 text-muted-foreground" />}
          {task.status === "failed" && <AlertCircle className="h-3 w-3 text-destructive" />}
        </div>
        <div className="min-w-0 flex-1">
          <div className="truncate font-medium">{fileName}</div>
          <div className="truncate text-[10px] text-muted-foreground/70">{kindLabel} - {task.path}</div>
          {task.status === "failed" && task.error && (
            <div className="mt-0.5 truncate text-[10px] text-destructive">{task.error}</div>
          )}
        </div>
        {task.status === "failed" && (
          <div className="flex shrink-0 items-center gap-1">
            <button
              onClick={() => onRetry(task.id)}
              className="rounded p-0.5 text-muted-foreground hover:bg-accent hover:text-foreground"
              title={t("common.retry")}
            >
              <RotateCcw className="h-3 w-3" />
            </button>
            <button
              onClick={() => onIgnore(task.id)}
              className="rounded p-0.5 text-muted-foreground hover:bg-destructive/20 hover:text-destructive"
              title={t("common.ignore")}
            >
              <X className="h-3 w-3" />
            </button>
          </div>
        )}
      </div>
    </div>
  )
}

function ActivityRow({ item, onCancel }: { item: ActivityItem; onCancel?: () => void }) {
  const { t } = useTranslation()
  const openPathInPreview = useWikiStore((s) => s.openPathInPreview)
  const project = useWikiStore((s) => s.project)

  function handleFileClick(filePath: string) {
    if (!project) return
    const pp = normalizePath(project.path)
    const fullPath = isAbsolutePath(filePath)
      ? normalizePath(filePath)
      : `${pp}/${filePath}`
    openPathInPreview(fullPath)
  }

  return (
    <div className="px-3 py-2 text-xs border-b border-border/50 last:border-b-0">
      <div className="flex items-start gap-2">
        <div className="mt-0.5 shrink-0">
          {item.status === "running" && <Loader2 className="h-3 w-3 animate-spin text-primary" />}
          {item.status === "done" && <CheckCircle2 className="h-3 w-3 text-emerald-500" />}
          {item.status === "error" && <AlertCircle className="h-3 w-3 text-destructive" />}
        </div>
        <div className="min-w-0 flex-1">
          <div className="font-medium">{item.title}</div>
          <div className="text-muted-foreground mt-0.5">{item.detail}</div>
        </div>
        {item.status === "running" && onCancel && (
          <button
            onClick={onCancel}
            className="shrink-0 p-0.5 rounded hover:bg-destructive/20 text-muted-foreground hover:text-destructive"
            title={t("common.cancel")}
          >
            <X className="h-3 w-3" />
          </button>
        )}
      </div>

      {/* File list with types */}
      {item.filesWritten.length > 0 && item.status === "done" && (
        <div className="mt-1.5 ml-5 flex flex-col gap-0.5">
          {item.filesWritten.map((filePath) => {
            const { icon: Icon, typeKey } = getFileTypeInfo(filePath)
            const fileName = getFileName(filePath)
            return (
              <button
                key={filePath}
                type="button"
                onClick={() => handleFileClick(filePath)}
                className="flex items-center gap-1.5 rounded px-1 py-0.5 text-left text-muted-foreground hover:bg-accent/50 hover:text-foreground transition-colors"
              >
                <Icon className="h-3 w-3 shrink-0" />
                <span className="text-[10px] font-medium text-muted-foreground/70 w-14 shrink-0">
                  {t(`activity.fileTypes.${typeKey}`, { defaultValue: wikiTypeLabel(typeKey) })}
                </span>
                <span className="truncate">{fileName}</span>
              </button>
            )
          })}
        </div>
      )}
    </div>
  )
}
