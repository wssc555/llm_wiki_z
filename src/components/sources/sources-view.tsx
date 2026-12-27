import { useState, useEffect, useCallback, useMemo, useRef } from "react"
import { open } from "@/lib/transport"
import {
  Plus,
  FileText,
  RefreshCw,
  BookOpen,
  BookOpenCheck,
  Loader2,
  Trash2,
  Folder,
  ChevronRight,
  ChevronDown,
  Link,
  ExternalLink,
  Search,
  X,
  CheckSquare,
  Square,
  MinusSquare,
  Undo2,
} from "lucide-react"
import { Button } from "@/components/ui/button"
import { Input } from "@/components/ui/input"
import { ScrollArea } from "@/components/ui/scroll-area"
import { Tooltip, TooltipContent, TooltipProvider, TooltipTrigger } from "@/components/ui/tooltip"
import { useWikiStore } from "@/stores/wiki-store"
import { createDirectory, listDirectory, openPathInProject, readFile } from "@/commands/fs"
import type { FileNode } from "@/types/wiki"
import { useTranslation } from "react-i18next"
import { useAppDialog } from "@/stores/app-dialog-store"
import { normalizePath } from "@/lib/path-utils"
import { decideDeleteClick } from "@/lib/sources-tree-delete"
import { rescanProjectFileSync } from "@/lib/project-file-sync"
import { sortFileNodes } from "@/lib/file-tree-order"
import {
  deleteSourceFile,
  deleteSourceFolder,
  deleteSourceFiles,
  enqueueSourceIngest,
  importBrowserFiles,
  importSourceFolder,
  isIngestableSourcePath,
  type SkippedSourceImport,
  type SourceImportResult,
} from "@/lib/source-lifecycle"
import { filterRawSourceTree } from "@/lib/source-filter"
import { refreshProjectFileTree } from "@/lib/project-file-tree-refresh"
import { Dialog, DialogContent, DialogDescription, DialogFooter, DialogHeader, DialogTitle } from "@/components/ui/dialog"
import { importSourceUrls, parseImportUrls, type UrlImportResult } from "@/lib/url-source-import"
import { listIngestedSourceIdentities } from "@/lib/ingest-cache"
import {
  IngestCommandPendingError,
  cancelTasks,
  ensureIngestWorkerReady,
  getQueue,
  subscribeIngestQueue,
  type IngestTask,
} from "@/lib/ingest-queue"
import {
  isRemovedSourceSync,
  listRemovedSources,
  removeSources,
  removedSourceKey,
  restoreSources,
  type RemovedSourceEntry,
} from "@/lib/removed-sources"
import {
  collectFilePaths,
  countFullySelectedFolders,
  countSelectedInTree,
  folderCheckState,
  orderSelectedPaths,
  pruneSelection,
  setFileSelected,
  setSelectionForFolder,
  setSelectionForPaths,
  setSelectionForTree,
  treeCheckState,
  type SourceCheckState,
} from "@/lib/source-selection"
import {
  batchIngestTargets,
  collectUnparsedFilePaths,
  isEmptyBatchIngestPlan,
  planBatchIngest,
  type BatchIngestPlan,
  type SourceIngestStatus,
} from "@/lib/source-batch-ingest"
import { runBatchIngestFlow, runRemoveSourcesFlow } from "@/lib/source-batch-actions"
import { clearProjectWikiData, getProjectWikiDataStats } from "@/lib/wiki-reset"
import { hasUsableLlm } from "@/lib/has-usable-llm"
import { getTaskLlmConfig } from "@/lib/llm-task-routing"

export type { SourceIngestStatus }

const SOURCE_TREE_INITIAL_ROWS = 160
const SOURCE_TREE_LOAD_BATCH = 160
const IMPORT_SKIP_INITIAL_ROWS = 100

/** Extensions offered to the browser file picker (accept attribute). */
const IMPORT_FILE_EXTENSIONS = [
  "md", "mdx", "txt", "org", "rtf", "pdf",
  "html", "htm", "xml",
  "doc", "docx", "docm", "xls", "xlsx", "xlsm", "xlsb",
  "ppt", "pps", "pot", "pptx", "pptm", "ppsx", "ppsm",
  "odt", "ods", "odp", "epub", "mobi", "pages", "numbers", "key",
  "json", "jsonl", "csv", "tsv", "yaml", "yml", "ndjson",
  "py", "js", "ts", "jsx", "tsx", "rs", "go", "java",
  "c", "cpp", "h", "rb", "php", "swift", "sql", "sh",
  "png", "jpg", "jpeg", "gif", "webp", "svg", "bmp", "tiff", "avif", "heic",
  "mp4", "webm", "mov", "avi", "mkv", "mp3", "wav", "ogg", "flac", "m4a",
]
const IMPORT_ACCEPT = IMPORT_FILE_EXTENSIONS.map((ext) => `.${ext}`).join(",")

/** Result banner shown after a batch extraction. */
export interface BatchIngestOutcome {
  queued: number
  overwritten: number
  skipped: number
}

export function SourcesView() {
  const { t } = useTranslation()
  const appDialog = useAppDialog()
  const project = useWikiStore((s) => s.project)
  const selectedFile = useWikiStore((s) => s.selectedFile)
  const setSelectedFile = useWikiStore((s) => s.setSelectedFile)
  const openFileInPreview = useWikiStore((s) => s.openFileInPreview)
  const llmConfig = useWikiStore((s) => s.llmConfig)
  const sourceWatchConfig = useWikiStore((s) => s.sourceWatchConfig)
  const dataVersion = useWikiStore((s) => s.dataVersion)
  const [sources, setSources] = useState<FileNode[]>([])
  const [importing, setImporting] = useState(false)
  const [ingestingPath, setIngestingPath] = useState<string | null>(null)
  const [refreshing, setRefreshing] = useState(false)
  const [refreshError, setRefreshError] = useState<string | null>(null)
  const [urlDialogOpen, setUrlDialogOpen] = useState(false)
  const [urlInput, setUrlInput] = useState("")
  const [urlError, setUrlError] = useState<string | null>(null)
  const [urlResults, setUrlResults] = useState<UrlImportResult[]>([])
  const [importOutcome, setImportOutcome] = useState<ImportOutcome | null>(null)
  const [showAllImportSkips, setShowAllImportSkips] = useState(false)
  const [batchBusy, setBatchBusy] = useState(false)
  const [batchOutcome, setBatchOutcome] = useState<BatchIngestOutcome | null>(null)
  const [clearBusy, setClearBusy] = useState(false)
  const [removedBusy, setRemovedBusy] = useState(false)
  const [actionNotice, setActionNotice] = useState<string | null>(null)
  const [ingestedIdentities, setIngestedIdentities] = useState<string[]>([])
  const [queueSnapshot, setQueueSnapshot] = useState<IngestTask[]>(() => [...getQueue()])
  const [sourceQuery, setSourceQuery] = useState("")
  /** Selected file paths (folders are derived, never stored). Session-only. */
  const [selectedPaths, setSelectedPaths] = useState<Set<string>>(() => new Set<string>())
  const [removedSources, setRemovedSources] = useState<RemovedSourceEntry[]>([])
  const [removedPanelOpen, setRemovedPanelOpen] = useState(false)
  /**
   * Path of the source-tree node currently in "click again to
   * confirm delete" state. Lifted up here (rather than living
   * inside SourceTree) for two reasons:
   *   1. Only one button can be armed at a time across the whole
   *      tree — clicking another delete disarms the prior one.
   *      Lifting state to the common ancestor makes that natural.
   *   2. The auto-disarm timer (5s) needs to survive across re-
   *      renders triggered by tree mutation; useEffect cleanup
   *      anchored here is the right scope.
   */
  const [pendingDeletePath, setPendingDeletePath] = useState<string | null>(null)

  // Auto-disarm: 5 seconds without a second click resets the
  // pending state. Prevents a stale armed button from firing if
  // the user walked away and came back. Cleared whenever the
  // pending path changes (so a fresh arm restarts the clock).
  useEffect(() => {
    if (!pendingDeletePath) return
    const t = setTimeout(() => setPendingDeletePath(null), 5000)
    return () => clearTimeout(t)
  }, [pendingDeletePath])

  const loadRemoved = useCallback(async () => {
    if (!project) {
      setRemovedSources([])
      return
    }
    try {
      setRemovedSources(await listRemovedSources(project.path))
    } catch (err) {
      console.warn("[sources] failed to load removed sources:", err)
      setRemovedSources([])
    }
  }, [project])

  useEffect(() => {
    void loadRemoved()
  }, [loadRemoved, dataVersion])

  const loadSources = useCallback(async () => {
    if (!project) return
    const pp = normalizePath(project.path)
    try {
      let tree: FileNode[]
      try {
        tree = await listDirectory(`${pp}/raw/sources`, true)
      } catch {
        // First run in a fresh project: the folder does not exist yet,
        // so create it and retry instead of surfacing a refresh error.
        await createDirectory(`${pp}/raw/sources`)
        tree = await listDirectory(`${pp}/raw/sources`, true)
      }
      // Removed files stay on disk but are hidden from the library tree.
      const removed = await listRemovedSources(pp).catch(() => [] as RemovedSourceEntry[])
      const removedKeys = new Set(removed.map((entry) => removedSourceKey(pp, entry.path)))
      setSources(
        filterRawSourceTree(tree, {
          isRemovedPath: (path) =>
            removedKeys.size > 0 && removedKeys.has(removedSourceKey(pp, path)),
        }),
      )
      setRefreshError(null)
    } catch (err) {
      setRefreshError(String(err))
      setSources([])
    }
  }, [project])

  useEffect(() => {
    loadSources()
  }, [loadSources, dataVersion])

  useEffect(() => {
    setSourceQuery("")
  }, [project?.id])

  // A different project has a different library: selection and the batch
  // result banner must not leak across project switches. The removed-sources
  // cache is keyed per project, so it is dropped for the previous project only
  // when the tree is reloaded.
  useEffect(() => {
    setSelectedPaths(new Set())
    setBatchOutcome(null)
    setActionNotice(null)
  }, [project?.id])

  useEffect(() => {
    if (!project) {
      setIngestedIdentities([])
      return
    }
    let active = true
    listIngestedSourceIdentities(project.path)
      .then((identities) => {
        if (active) setIngestedIdentities(identities)
      })
      .catch(() => {
        if (active) setIngestedIdentities([])
      })
    return () => {
      active = false
    }
  }, [project, dataVersion])

  useEffect(() => {
    return subscribeIngestQueue((tasks) => setQueueSnapshot([...tasks]))
  }, [project])

  const sourceStatuses = useMemo(() => {
    const statuses = new Map<string, SourceIngestStatus>()
    if (!project) return statuses
    const pp = normalizePath(project.path)
    for (const identity of ingestedIdentities) {
      statuses.set(`${pp}/raw/sources/${normalizePath(identity)}`, "ingested")
    }
    for (const task of queueSnapshot) {
      if (task.kind !== "ingest" || task.projectId !== project.id || task.status === "done") continue
      const path = normalizePath(task.sourcePath)
      statuses.set(path.startsWith("/") || /^[A-Za-z]:\//.test(path) ? path : `${pp}/${path}`, task.status)
    }
    return statuses
  }, [ingestedIdentities, project, queueSnapshot])
  const filteredSources = useMemo(
    () => filterSourceTreeByQuery(sources, sourceQuery),
    [sourceQuery, sources],
  )
  const totalSourceCount = useMemo(() => countFiles(sources), [sources])
  const filteredSourceCount = useMemo(() => countFiles(filteredSources), [filteredSources])

  // Selection survives a tree refresh but not a vanished file.
  useEffect(() => {
    setSelectedPaths((current) => (current.size === 0 ? current : pruneSelection(current, sources)))
  }, [sources])

  const treePaths = useMemo(() => new Set(collectFilePaths(sources)), [sources])
  const selectedCount = useMemo(
    () => countSelectedInTree(sources, selectedPaths),
    [selectedPaths, sources],
  )
  /** Selected files currently visible under the search filter. */
  const visibleSelectedCount = useMemo(
    () => countSelectedInTree(filteredSources, selectedPaths),
    [filteredSources, selectedPaths],
  )
  /**
   * Selected files hidden by the search filter. Folder ticks resolve the
   * ORIGINAL folder, so filtering a folder tick covers files the user cannot
   * currently see — surfaces that in the tooltip / confirm dialogs.
   */
  const hiddenSelectedCount = selectedCount - visibleSelectedCount
  const batchPlan = useMemo<BatchIngestPlan>(() => {
    if (!project) return planBatchIngest({ selectedPaths: [], statuses: sourceStatuses })
    const pp = normalizePath(project.path)
    return planBatchIngest({
      selectedPaths: orderSelectedPaths(sources, selectedPaths),
      statuses: sourceStatuses,
      treePaths,
      isRemoved: (path) => isRemovedSourceSync(pp, path),
    })
  }, [project, selectedPaths, sourceStatuses, sources, treePaths])
  const batchTargets = useMemo(() => batchIngestTargets(batchPlan), [batchPlan])
  /** Files still waiting for their first successful extraction. */
  const unparsedPaths = useMemo(
    () => collectUnparsedFilePaths(sources, sourceStatuses),
    [sources, sourceStatuses],
  )

  async function handleRefreshSources() {
    if (!project || refreshing) return
    setRefreshing(true)
    try {
      await rescanProjectFileSync(project, useWikiStore.getState().sourceWatchConfig)
      setRefreshError(null)
    } catch (err) {
      console.warn("[sources] failed to rescan project files:", err)
      setRefreshError(String(err))
    } finally {
      await loadSources()
      setRefreshing(false)
    }
  }

  function handleImport() {
    if (!project || importing) return
    // The WebUI has no native file picker, so use the browser's own
    // file input; each selected file is uploaded into raw/sources.
    const input = document.createElement("input")
    input.type = "file"
    input.multiple = true
    input.accept = IMPORT_ACCEPT
    input.onchange = async () => {
      const files = Array.from(input.files ?? [])
      if (files.length === 0) return
      setImporting(true)
      setImportOutcome(null)
      setShowAllImportSkips(false)
      try {
        const result = await importBrowserFiles(project, files, llmConfig, sourceWatchConfig)
        setImportOutcome(summarizeImportOutcome(result, null))
        await loadSources()
      } catch (err) {
        console.error("Failed to import files:", err)
        setImportOutcome(summarizeImportOutcome(null, err))
      } finally {
        setImporting(false)
      }
    }
    input.click()
  }

  async function handleImportFolder() {
    if (!project) return

    const selected = await open({
      directory: true,
      title: t("sources.importSourceFolder"),
    })

    if (!selected || typeof selected !== "string") return

    setImporting(true)
    setImportOutcome(null)
    setShowAllImportSkips(false)
    try {
      const result = await importSourceFolder(project, selected, llmConfig, sourceWatchConfig)
      setImportOutcome(summarizeImportOutcome(result, null))
      await loadSources()
    } catch (err) {
      console.error(`Failed to import folder:`, err)
      setImportOutcome(summarizeImportOutcome(null, err))
    } finally {
      setImporting(false)
    }
  }

  async function handleImportUrls() {
    if (!project || importing) return
    let urls: string[]
    try {
      urls = parseImportUrls(urlInput)
      if (urls.length === 0) throw new Error(t("sources.urlImport.empty"))
    } catch (error) {
      setUrlError(error instanceof Error ? error.message : String(error))
      return
    }
    setImporting(true)
    setUrlError(null)
    setUrlResults([])
    try {
      const results = await importSourceUrls(project, urls, llmConfig, sourceWatchConfig)
      setUrlResults(results)
      await loadSources()
      if (results.every((result) => result.path && !result.error)) setUrlInput("")
    } finally {
      setImporting(false)
    }
  }

  async function handleOpenSource(node: FileNode) {
    try {
      const content = await readFile(node.path)
      openFileInPreview(node.path, content)
    } catch (err) {
      console.error("Failed to read source:", err)
    }
  }

  async function handleOpenSourceExternally(node: FileNode) {
    if (!project) return
    try {
      await openPathInProject(project.path, node.path)
    } catch (err) {
      console.error("Failed to open source externally:", err)
      await appDialog.alert({ message: t("sources.openExternalFailed", {
        name: node.name,
        error: String(err),
      }) })
    }
  }

  async function handleDelete(node: FileNode) {
    if (!project) return
    const pp = normalizePath(project.path)
    // Confirmation now lives in the SourceTree component as a
    // two-stage button (click once = "Confirm", click again =
    // delete). Reaching this handler means the user has already
    // confirmed via the inline UI, so we proceed unconditionally.
    try {
      const result = await deleteSourceFile(pp, node.path)
      // Step 8: Refresh everything (UI side — must run with parent
      // context, hence kept here rather than inside the helper).
      await loadSources()
      await refreshProjectFileTree(pp, {
        projectId: project.id,
        bumpDataVersion: true,
      })
      if (
        selectedFile === node.path ||
        result.deletedWikiPaths.includes(selectedFile ?? "")
      ) {
        setSelectedFile(null)
      }
    } catch (err) {
      console.error("Failed to delete source:", err)
      await appDialog.alert({ message: `Failed to delete: ${err}` })
    }
  }

  /**
   * Recursive folder delete. Walks the folder tree, runs the
   * wiki-cascade for every individual file inside (so any
   * derived wiki pages, embeddings, log entries get cleaned up
   * the same way as a single-file delete), then removes the
   * folder itself with `deleteFile` — which dispatches to
   * `remove_dir_all` Rust-side, taking the now-empty (or near-
   * empty) directory tree with it including any leftover dotdir
   * cache files we didn't explicitly target.
   *
   * Errors on individual files are logged and skipped; the batch
   * keeps going so partial cleanup is preferred over an all-or-
   * nothing failure that leaves the tree half-deleted.
   */
  async function handleDeleteFolder(folder: FileNode) {
    if (!project) return
    const pp = normalizePath(project.path)
    try {
      const result = await deleteSourceFolder(pp, folder)
      await loadSources()
      await refreshProjectFileTree(pp, {
        projectId: project.id,
        bumpDataVersion: true,
      })
      if (
        selectedFile?.startsWith(folder.path + "/") ||
        result.deletedWikiPaths.includes(selectedFile ?? "")
      ) {
        setSelectedFile(null)
      }
    } catch (err) {
      console.error("Failed to delete folder:", err)
      await appDialog.alert({ message: `Failed to delete folder: ${err}` })
    }
  }

  async function handleIngest(node: FileNode) {
    if (!project || ingestingPath) return
    // Re-ingest goes through the same automated queue path as a fresh
    // import (`handleImport` above). Earlier this used `startIngest`,
    // which opens an interactive chat → user clicks "Save to Wiki" →
    // `executeIngestWrites`. That had two problems: (a) it duplicated
    // the auto-pipeline so features like image cascade had to be
    // wired in twice, and (b) the interactive flow surprised users
    // who expected a fresh-import re-run. One button, one path now.
    setIngestingPath(node.path)
    try {
      await enqueueSourceIngest(project, [node.path], llmConfig)
    } catch (err) {
      console.error("Failed to enqueue ingest:", err)
    } finally {
      setIngestingPath(null)
    }
  }

  function toggleFileSelection(path: string, selected: boolean) {
    setSelectedPaths((current) => setFileSelected(current, path, selected))
  }

  function toggleFolderSelection(folder: FileNode, selected: boolean) {
    // The click comes from the possibly search-filtered tree; resolve the
    // original folder so a folder tick covers the full subtree.
    const original = findNodeByPath(sources, folder.path) ?? folder
    setSelectedPaths((current) => setSelectionForFolder(current, original, selected))
  }

  function toggleVisibleSelection(selected: boolean) {
    setSelectedPaths((current) => setSelectionForTree(current, filteredSources, selected))
  }

  /**
   * Batch extraction (design doc §5.2). One entry point: the plan splits the
   * selection into first-time extractions and already-ingested files; the
   * latter trigger a destructive overwrite confirmation which, when declined,
   * aborts the whole batch. Call order lives in `runBatchIngestFlow`.
   */
  async function handleBatchIngest() {
    if (!project || batchBusy) return
    if (isEmptyBatchIngestPlan(batchPlan)) return
    const pp = normalizePath(project.path)

    setBatchBusy(true)
    setBatchOutcome(null)
    setActionNotice(null)
    try {
      const outcome = await runBatchIngestFlow(batchPlan, batchTargets, {
        confirmOverwrite: (overwriteCount, count) =>
          appDialog.confirm({
            title: t("sources.batchIngest"),
            message: t("sources.batchIngestOverwriteConfirm", { count, overwriteCount }),
            confirmLabel: t("sources.batchIngest"),
            variant: "destructive",
          }),
        checkReady: () => ensureIngestWorkerReady(project.id),
        cancelQueued: (paths) => cancelQueuedSourcesForPaths(project.id, pp, paths),
        deleteDerived: (paths) =>
          deleteSourceFiles(pp, paths, {
            fileAlreadyDeleted: true,
            logReason: "force re-ingest",
          }),
        enqueue: (paths) => enqueueSourceIngest(project, paths, llmConfig),
      })
      if (!outcome.confirmed) return
      // enqueueSourceIngest short-circuits to [] when no usable model is
      // configured — say so explicitly instead of a confusing "queued 0".
      if (outcome.queued === 0 && !hasUsableLlm(getTaskLlmConfig("ingest", llmConfig))) {
        setActionNotice(t("sources.batchIngestNoLlm", { count: batchTargets.length }))
        return
      }
      setBatchOutcome({
        queued: outcome.queued,
        overwritten: outcome.overwritten,
        skipped: outcome.skipped,
      })
    } catch (err) {
      console.error("Failed to enqueue batch ingest:", err)
      const message = err instanceof Error ? err.message : String(err)
      setActionNotice(t(
        err instanceof IngestCommandPendingError
          ? "sources.batchIngestPendingApplication"
          : "sources.batchIngestSubmitFailed",
        { message },
      ))
      setBatchOutcome({ queued: 0, overwritten: 0, skipped: batchTargets.length })
    } finally {
      setBatchBusy(false)
    }
  }

  /**
   * Remove the selection from the library without touching the files on disk
   * (design doc §5.3): confirm → cancel queued work → clean the derived wiki
   * data → record the paths in the removed-sources list. Call order lives in
   * `runRemoveSourcesFlow`.
   */
  async function handleRemoveSelected() {
    if (!project || batchBusy) return
    const pp = normalizePath(project.path)
    const paths = orderSelectedPaths(sources, selectedPaths)
    if (paths.length === 0) return
    const folderCount = countFullySelectedFolders(sources, selectedPaths)

    setBatchBusy(true)
    setActionNotice(null)
    try {
      const result = await runRemoveSourcesFlow(paths, {
        confirmRemove: () =>
          appDialog.confirm({
            title: t("sources.remove"),
            message:
              t("sources.removeConfirm", { count: paths.length, folders: folderCount }) +
              (hiddenSelectedCount > 0
                ? `\n\n${t("sources.removeConfirmHidden", { hidden: hiddenSelectedCount })}`
                : ""),
            confirmLabel: t("sources.remove"),
            variant: "destructive",
          }),
        cancelQueued: (ps) => cancelQueuedSourcesForPaths(project.id, pp, ps),
        deleteDerived: (ps) =>
          deleteSourceFiles(pp, ps, {
            fileAlreadyDeleted: true,
            logReason: "removed",
          }),
        persistRemoval: (ps) => removeSources(pp, ps),
      })
      if (!result.confirmed) return
      const removedKeys = new Set(result.removed.map((path) => normalizePath(path)))
      setSelectedPaths(new Set())
      setPendingDeletePath(null)
      if (selectedFile && removedKeys.has(normalizePath(selectedFile))) {
        setSelectedFile(null)
      }
      await loadRemoved()
      await loadSources()
      await refreshProjectFileTree(pp, { projectId: project.id, bumpDataVersion: true })
    } catch (err) {
      console.error("Failed to remove sources:", err)
      await appDialog.alert({ message: String(err) })
    } finally {
      setBatchBusy(false)
    }
  }

  /** Put a removed source back into the tree (its derived data is gone). */
  async function handleRestoreRemoved(entry: RemovedSourceEntry) {
    if (!project || removedBusy) return
    const pp = normalizePath(project.path)
    setRemovedBusy(true)
    setActionNotice(null)
    try {
      const result = await restoreSources(pp, [entry.path])
      if (result.missing.length > 0) {
        await appDialog.alert({ message: t("sources.removedPanel.missing") })
      } else {
        setActionNotice(t("sources.removedPanel.restored", { count: result.restored.length }))
      }
      await loadRemoved()
      await loadSources()
      await refreshProjectFileTree(pp, { projectId: project.id, bumpDataVersion: true })
    } catch (err) {
      console.error("Failed to restore source:", err)
      await appDialog.alert({ message: String(err) })
    } finally {
      setRemovedBusy(false)
    }
  }

  /**
   * Clear all wiki data (design doc §5.4): every derived page, media, vector,
   * ingest and parse cache — raw sources and project settings stay.
   */
  async function handleClearAllData() {
    if (!project || clearBusy) return
    const pp = normalizePath(project.path)
    setClearBusy(true)
    setActionNotice(null)
    try {
      const stats = await getProjectWikiDataStats(pp)
      const confirmed = await appDialog.confirm({
        title: t("sources.clearAllData"),
        message: t("sources.clearAllDataConfirm", {
          pages: stats.pages,
          mediaDirs: stats.mediaDirs,
          vectors: stats.vectors,
        }),
        confirmLabel: t("sources.clearAllData"),
        variant: "destructive",
      })
      if (!confirmed) return

      const result = await clearProjectWikiData(pp, { projectId: project.id })
      setSelectedPaths(new Set())
      await loadSources()
      await refreshProjectFileTree(pp, { projectId: project.id, bumpDataVersion: true })
      await appDialog.alert({
        message: t("sources.clearAllDataResult", { pages: result.deletedPages }),
      })
    } catch (err) {
      console.error("Failed to clear project wiki data:", err)
      await appDialog.alert({ message: String(err) })
    } finally {
      setClearBusy(false)
    }
  }

  const visibleCheckState = useMemo(
    () => treeCheckState(filteredSources, selectedPaths),
    [filteredSources, selectedPaths],
  )
  const extractTooltip =
    hiddenSelectedCount > 0
      ? `${t("sources.batchIngestTooltip", {
          count: batchTargets.length,
          overwriteCount: batchPlan.toOverwrite.length,
        })} ${t("sources.batchIngestTooltipHidden", { hidden: hiddenSelectedCount })}`
      : t("sources.batchIngestTooltip", {
          count: batchTargets.length,
          overwriteCount: batchPlan.toOverwrite.length,
        })

  return (
    <TooltipProvider delay={300}>
      <div className="flex h-full flex-col">
      <div className="flex items-center justify-between border-b px-4 py-3">
        <h2 className="text-sm font-semibold">{t("sources.title")}</h2>
        <div className="flex flex-wrap justify-end gap-1">
          <Tooltip>
            <TooltipTrigger
              render={
                <Button
                  variant="ghost"
                  size="icon"
                  onClick={handleRefreshSources}
                  disabled={refreshing}
                  aria-label={t("sources.refreshFolder")}
                />
              }
            >
              <RefreshCw className={`h-4 w-4 ${refreshing ? "animate-spin" : ""}`} />
            </TooltipTrigger>
            <TooltipContent side="bottom" align="end" className="max-w-80 whitespace-normal leading-relaxed">
              {t("sources.refreshFolderTooltip")}
            </TooltipContent>
          </Tooltip>
          <Button size="sm" onClick={handleImport} disabled={importing}>
            <Plus className="mr-1 h-4 w-4" />
            {importing ? t("sources.importing") : t("sources.import")}
          </Button>
          <Button size="sm" onClick={handleImportFolder} disabled={importing}>
            <Plus className="mr-1 h-4 w-4" />
            {t("sources.importFolder", "Folder")}
          </Button>
          <Button size="sm" onClick={() => setUrlDialogOpen(true)} disabled={importing}>
            <Link className="mr-1 h-4 w-4" />
            {t("sources.importUrls")}
          </Button>
          <Button
            variant="destructive"
            size="sm"
            onClick={() => void handleClearAllData()}
            disabled={!project || clearBusy}
          >
            {clearBusy
              ? <Loader2 className="mr-1 h-4 w-4 animate-spin" />
              : <Trash2 className="mr-1 h-4 w-4" />}
            {t("sources.clearAllData")}
          </Button>
        </div>
      </div>

      <Dialog open={urlDialogOpen} onOpenChange={setUrlDialogOpen}>
        <DialogContent className="sm:max-w-lg">
          <DialogHeader>
            <DialogTitle>{t("sources.urlImport.title")}</DialogTitle>
            <DialogDescription>{t("sources.urlImport.description")}</DialogDescription>
          </DialogHeader>
          <textarea
            className="min-h-44 w-full resize-y rounded-md border bg-background px-3 py-2 font-mono text-sm outline-none focus-visible:ring-2 focus-visible:ring-ring"
            value={urlInput}
            onChange={(event) => {
              setUrlInput(event.target.value)
              setUrlError(null)
              setUrlResults([])
            }}
            placeholder={t("sources.urlImport.placeholder")}
            disabled={importing}
          />
          {urlError && <p className="text-sm text-destructive">{urlError}</p>}
          {urlResults.length > 0 && (
            <div className="max-h-40 space-y-1 overflow-auto rounded-md border p-2 text-xs">
              {urlResults.map((result) => (
                <div key={result.url} className={result.error ? "text-destructive" : "text-muted-foreground"}>
                  <span className="break-all">{result.url}</span>
                  <span className="ml-2">{result.error ?? t("sources.urlImport.imported")}</span>
                </div>
              ))}
            </div>
          )}
          <DialogFooter>
            <Button variant="outline" onClick={() => setUrlDialogOpen(false)} disabled={importing}>
              {t("common.close")}
            </Button>
            <Button onClick={() => void handleImportUrls()} disabled={importing || !urlInput.trim()}>
              {importing ? t("sources.importing") : t("sources.urlImport.submit")}
            </Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>

      {sources.length > 0 && (
        <div className="space-y-2 border-b px-4 py-2.5">
          <div className="flex items-center gap-2">
            <SelectionCheckbox
              state={visibleCheckState}
              label={t("sources.selection.selectAll")}
              onToggle={() => toggleVisibleSelection(visibleCheckState !== "checked")}
            />
            <span className="text-xs text-muted-foreground">
              {t("sources.selection.selectedCount", { count: selectedCount })}
            </span>
            {unparsedPaths.length > 0 && (
              <Button
                size="sm"
                variant="outline"
                className="h-7 px-2 text-xs"
                onClick={() =>
                  setSelectedPaths((current) =>
                    setSelectionForPaths(current, unparsedPaths, true),
                  )
                }
              >
                <CheckSquare className="mr-1 h-3.5 w-3.5" />
                {t("sources.selection.selectUnparsed", { count: unparsedPaths.length })}
              </Button>
            )}
            {selectedCount > 0 && (
              <div className="ml-auto flex items-center gap-1">
                <Tooltip>
                  <TooltipTrigger
                    render={
                      <Button
                        size="sm"
                        className="h-7 px-2 text-xs"
                        onClick={() => void handleBatchIngest()}
                        disabled={batchBusy || isEmptyBatchIngestPlan(batchPlan)}
                      />
                    }
                  >
                    {batchBusy
                      ? <Loader2 className="mr-1 h-3.5 w-3.5 animate-spin" />
                      : <BookOpenCheck className="mr-1 h-3.5 w-3.5" />}
                    {t("sources.batchIngest")}
                  </TooltipTrigger>
                  <TooltipContent side="bottom" align="end" className="max-w-80 whitespace-normal leading-relaxed">
                    {extractTooltip}
                  </TooltipContent>
                </Tooltip>
                <Button
                  size="sm"
                  variant="outline"
                  className="h-7 px-2 text-xs"
                  onClick={() => void handleRemoveSelected()}
                  disabled={batchBusy}
                >
                  <Trash2 className="mr-1 h-3.5 w-3.5" />
                  {t("sources.remove")}
                </Button>
                <Button
                  size="sm"
                  variant="ghost"
                  className="h-7 px-2 text-xs"
                  onClick={() => setSelectedPaths(new Set())}
                >
                  {t("sources.selection.clear")}
                </Button>
              </div>
            )}
          </div>
          <div className="relative">
            <Search className="pointer-events-none absolute left-2.5 top-1/2 h-4 w-4 -translate-y-1/2 text-muted-foreground" />
            <Input
              value={sourceQuery}
              onChange={(event) => setSourceQuery(event.target.value)}
              placeholder={t("sources.searchPlaceholder")}
              aria-label={t("sources.searchPlaceholder")}
              className="h-8 pl-8 pr-8"
            />
            {sourceQuery && (
              <Button
                type="button"
                variant="ghost"
                size="icon"
                className="absolute right-0.5 top-1/2 h-7 w-7 -translate-y-1/2"
                onClick={() => setSourceQuery("")}
                aria-label={t("sources.clearSearch")}
              >
                <X className="h-3.5 w-3.5" />
              </Button>
            )}
          </div>
        </div>
      )}

      <ScrollArea className="min-h-0 flex-1 overflow-hidden">
        {refreshError && (
          <div className="mx-4 mt-3 rounded-md border border-destructive/30 bg-destructive/10 px-3 py-2 text-xs text-destructive">
            {t("sources.refreshFailed", {
              defaultValue: "Failed to refresh sources: {{error}}",
              error: refreshError,
            })}
          </div>
        )}
        {importOutcome && (
          <div className="mx-4 mt-3 space-y-1 rounded-md border border-destructive/30 bg-destructive/10 px-3 py-2 text-xs text-destructive">
            <div className="flex items-start justify-between gap-2">
              <span className="font-medium">
                {importOutcome.error
                  ? t("sources.importSkip.failed", {
                      defaultValue: "Import failed: {{error}}",
                      error: importOutcome.error,
                    })
                  : t("sources.importSkip.summary", {
                      defaultValue: "Imported {{imported}}, skipped {{skipped}}",
                      imported: importOutcome.importedCount,
                      skipped: importOutcome.skipped.length,
                    })}
              </span>
              <button
                type="button"
                onClick={() => setImportOutcome(null)}
                className="shrink-0 rounded p-0.5 hover:bg-destructive/20"
                aria-label={t("common.dismiss", { defaultValue: "Dismiss" })}
              >
                <X className="h-3 w-3" />
              </button>
            </div>
            {importOutcome.skipped
              .slice(0, showAllImportSkips ? undefined : IMPORT_SKIP_INITIAL_ROWS)
              .map((item, index) => (
                <div key={`${item.name}-${index}`} className="pl-1">
                  {item.name}
                  {": "}
                  {t(`sources.importSkip.reason.${item.reason}`, {
                    defaultValue: item.reason,
                  })}
                  {item.detail ? ` (${item.detail})` : ""}
                </div>
              ))}
            {importOutcome.skipped.length > IMPORT_SKIP_INITIAL_ROWS && (
              <button
                type="button"
                className="pl-1 font-medium underline underline-offset-2"
                onClick={() => setShowAllImportSkips((current) => !current)}
              >
                {showAllImportSkips
                  ? t("sources.importSkip.showLess")
                  : t("sources.importSkip.showRemaining", {
                      count: importOutcome.skipped.length - IMPORT_SKIP_INITIAL_ROWS,
                    })}
              </button>
            )}
          </div>
        )}
        {batchOutcome && (
          <div className="mx-4 mt-3 flex items-start justify-between gap-2 rounded-md border border-primary/30 bg-primary/10 px-3 py-2 text-xs">
            <span>
              {t("sources.batchIngestResult", {
                queued: batchOutcome.queued,
                overwritten: batchOutcome.overwritten,
                skipped: batchOutcome.skipped,
              })}
            </span>
            <button
              type="button"
              onClick={() => setBatchOutcome(null)}
              className="shrink-0 rounded p-0.5 hover:bg-primary/20"
              aria-label={t("common.dismiss", { defaultValue: "Dismiss" })}
            >
              <X className="h-3 w-3" />
            </button>
          </div>
        )}
        {actionNotice && (
          <div className="mx-4 mt-3 flex items-start justify-between gap-2 rounded-md border border-primary/30 bg-primary/10 px-3 py-2 text-xs">
            <span>{actionNotice}</span>
            <button
              type="button"
              onClick={() => setActionNotice(null)}
              className="shrink-0 rounded p-0.5 hover:bg-primary/20"
              aria-label={t("common.dismiss", { defaultValue: "Dismiss" })}
            >
              <X className="h-3 w-3" />
            </button>
          </div>
        )}
        {sources.length === 0 ? (
          <div className="flex flex-col items-center justify-center gap-3 p-8 text-center text-sm text-muted-foreground">
            <p>{t("sources.noSources")}</p>
            <p>{t("sources.importHint")}</p>
            <div className="flex gap-2">
              <Button variant="outline" size="sm" onClick={handleImport}>
                <Plus className="mr-1 h-4 w-4" />
                {t("sources.importFiles")}
              </Button>
              <Button variant="outline" size="sm" onClick={handleImportFolder}>
                <Plus className="mr-1 h-4 w-4" />
                {t("sources.importFolder")}
              </Button>
            </div>
          </div>
        ) : filteredSources.length === 0 ? (
          <div className="flex h-32 items-center justify-center px-6 text-center text-sm text-muted-foreground">
            {t("sources.noSearchResults", { query: sourceQuery.trim() })}
          </div>
        ) : (
          <div className="p-2">
            <SourceTree
              nodes={filteredSources}
              onOpen={handleOpenSource}
              onOpenExternal={handleOpenSourceExternally}
              onIngest={handleIngest}
              onDelete={handleDelete}
              onDeleteFolder={handleDeleteFolder}
              pendingDeletePath={pendingDeletePath}
              setPendingDeletePath={setPendingDeletePath}
              ingestingPath={ingestingPath}
              sourceStatuses={sourceStatuses}
              selection={selectedPaths}
              onToggleFile={toggleFileSelection}
              onToggleFolder={toggleFolderSelection}
              forceExpanded={Boolean(sourceQuery.trim())}
            />
          </div>
        )}
      </ScrollArea>

      {removedSources.length > 0 && (
        <div className="border-t px-4 py-2 text-xs">
          <button
            type="button"
            onClick={() => setRemovedPanelOpen((open) => !open)}
            className="flex w-full items-center gap-1 text-muted-foreground hover:text-foreground"
            aria-expanded={removedPanelOpen}
          >
            {removedPanelOpen
              ? <ChevronDown className="h-3.5 w-3.5 shrink-0" />
              : <ChevronRight className="h-3.5 w-3.5 shrink-0" />}
            {t("sources.removedPanel.title", { count: removedSources.length })}
          </button>
          {removedPanelOpen && (
            <div className="mt-2 max-h-40 space-y-1 overflow-auto">
              {removedSources.map((entry) => (
                <div key={entry.path} className="flex items-center gap-2">
                  <span className="truncate text-muted-foreground" title={entry.path}>{entry.path}</span>
                  <span className="shrink-0 text-[10px] text-muted-foreground/60">
                    {formatRemovedAt(entry.removedAt)}
                  </span>
                  <Button
                    size="sm"
                    variant="ghost"
                    className="ml-auto h-6 shrink-0 px-1.5 text-[11px]"
                    disabled={removedBusy}
                    onClick={() => void handleRestoreRemoved(entry)}
                  >
                    <Undo2 className="mr-1 h-3 w-3" />
                    {t("sources.removedPanel.restore")}
                  </Button>
                </div>
              ))}
            </div>
          )}
        </div>
      )}

      {/* Footer keeps only the file statistics: both actions moved to the
          header (refresh folder is the icon button there, clear-all is the
          destructive button at the end). */}
      <div className="flex items-center gap-2 border-t px-4 py-2 text-xs text-muted-foreground">
        <span>
          {sourceQuery.trim()
            ? t("sources.filteredSourceCount", {
                count: filteredSourceCount,
                total: totalSourceCount,
              })
            : t("sources.sourceCount", { count: totalSourceCount })}
        </span>
      </div>
      </div>
    </TooltipProvider>
  )
}

function formatRemovedAt(timestamp: number): string {
  const date = new Date(timestamp)
  if (Number.isNaN(date.getTime())) return ""
  return date.toLocaleDateString()
}

/**
 * Cancel pending/processing ingest tasks covering the given source paths.
 * `cancelTask`/`cancelTasks` need absolute paths to match the queue's stored
 * relative paths, so both spellings are accepted here.
 */
async function cancelQueuedSourcesForPaths(
  projectId: string,
  projectPath: string,
  paths: readonly string[],
): Promise<number> {
  if (paths.length === 0) return 0
  const pp = normalizePath(projectPath)
  const wanted = new Set(paths.map((path) => normalizePath(path)))
  const ids = getQueue()
    .filter((task) => task.kind === "ingest" && task.projectId === projectId)
    .filter((task) => task.status === "pending" || task.status === "processing")
    .filter((task) => {
      const queued = normalizePath(task.sourcePath)
      const absolute = queued.startsWith("/") || /^[A-Za-z]:\//.test(queued)
        ? queued
        : `${pp}/${queued}`
      return wanted.has(absolute) || wanted.has(queued)
    })
    .map((task) => task.id)
  if (ids.length === 0) return 0
  try {
    return await cancelTasks(ids)
  } catch (err) {
    console.warn("[sources] failed to cancel queued tasks:", err)
    return 0
  }
}

/**
 * Tri-state checkbox used by the select-all and per-row affordances. Rendered
 * as a button rather than a native input so indeterminate, keyboard focus and
 * row-click bubbling all stay under our control.
 */
function SelectionCheckbox({
  state,
  label,
  onToggle,
}: {
  state: SourceCheckState
  label: string
  onToggle: () => void
}) {
  const checked = state === "checked"
  const indeterminate = state === "indeterminate"
  return (
    <button
      type="button"
      role="checkbox"
      aria-checked={indeterminate ? "mixed" : checked}
      aria-label={label}
      title={label}
      onClick={(event) => {
        event.stopPropagation()
        onToggle()
      }}
      className="flex h-6 w-6 shrink-0 items-center justify-center rounded text-muted-foreground hover:text-foreground"
    >
      {checked ? (
        <CheckSquare className="h-4 w-4 text-primary" />
      ) : indeterminate ? (
        <MinusSquare className="h-4 w-4 text-primary/70" />
      ) : (
        <Square className="h-4 w-4 text-muted-foreground/60" />
      )}
    </button>
  )
}

interface SourceTreeRow {
  node: FileNode
  depth: number
}

function countFiles(nodes: FileNode[]): number {
  let count = 0
  for (const node of nodes) {
    if (node.is_dir && node.children) {
      count += countFiles(node.children)
    } else if (!node.is_dir) {
      count++
    }
  }
  return count
}

export interface ImportOutcome {
  importedCount: number
  skipped: SkippedSourceImport[]
  error: string | null
}

/**
 * Decides whether an import needs to say anything to the user.
 * A clean import stays quiet; anything skipped or thrown gets reported.
 */
export function summarizeImportOutcome(
  result: SourceImportResult | null,
  error: unknown,
): ImportOutcome | null {
  if (error) {
    return {
      importedCount: result?.imported.length ?? 0,
      skipped: result?.skipped ?? [],
      error: error instanceof Error ? error.message : String(error),
    }
  }
  if (!result || result.skipped.length === 0) return null
  return { importedCount: result.imported.length, skipped: result.skipped, error: null }
}

export function filterSourceTreeByQuery(
  nodes: readonly FileNode[],
  query: string,
): FileNode[] {
  const needle = query.trim().normalize("NFKC").toLocaleLowerCase()
  if (!needle) return [...nodes]

  const visit = (node: FileNode): FileNode | null => {
    const haystack = `${node.name}\n${normalizePath(node.path)}`
      .normalize("NFKC")
      .toLocaleLowerCase()
    if (haystack.includes(needle)) return node
    if (!node.is_dir || !node.children) return null
    const children = node.children
      .map(visit)
      .filter((child): child is FileNode => child !== null)
    return children.length > 0 ? { ...node, children } : null
  }

  return nodes.map(visit).filter((node): node is FileNode => node !== null)
}

/**
 * A file is a batch-ingest candidate when it has not been ingested yet, is
 * not currently pending/processing/failed in the ingest queue, and is not on
 * the removed-sources exclusion list (design §5.1 接入点 3). Already ingested
 * sources are skipped — this pure helper drives per-folder backlog counts;
 * the batch toolbar uses `planBatchIngest` instead because it also handles
 * the overwrite split.
 */
function isIngestCandidate(
  node: FileNode,
  sourceStatuses: ReadonlyMap<string, SourceIngestStatus>,
  isRemovedPath?: (path: string) => boolean,
): boolean {
  if (isRemovedPath?.(node.path)) return false
  return (
    (sourceStatuses.get(normalizePath(node.path)) ?? "not-ingested") === "not-ingested" &&
    isIngestableSourcePath(node.path)
  )
}

/**
 * Collect every batch-ingest candidate file from a tree (or subtree).
 * Retained as a pure utility (folder backlog counts, tests); the toolbar's
 * extract action goes through `planBatchIngest` so already-ingested files are
 * handled by the conditional overwrite confirmation. Removed sources are
 * skipped when an `isRemovedPath` predicate is supplied.
 */
export function collectIngestCandidates(
  nodes: readonly FileNode[],
  sourceStatuses: ReadonlyMap<string, SourceIngestStatus>,
  isRemovedPath?: (path: string) => boolean,
): FileNode[] {
  const files: FileNode[] = []
  const visit = (node: FileNode): void => {
    if (node.is_dir) {
      for (const child of node.children ?? []) visit(child)
      return
    }
    if (isIngestCandidate(node, sourceStatuses, isRemovedPath)) files.push(node)
  }
  for (const node of nodes) visit(node)
  return files
}

/**
 * Count batch-ingest candidates per folder over the ORIGINAL (unfiltered)
 * sources tree. The Sources tree can be pruned by the search filter, so the
 * per-folder "extract folder" affordance must rely on full-subtree counts.
 * Removed sources are skipped when an `isRemovedPath` predicate is supplied.
 */
export function countIngestCandidatesByFolder(
  nodes: readonly FileNode[],
  sourceStatuses: ReadonlyMap<string, SourceIngestStatus>,
  isRemovedPath?: (path: string) => boolean,
): Map<string, number> {
  const counts = new Map<string, number>()
  const visit = (node: FileNode): number => {
    if (!node.is_dir) return isIngestCandidate(node, sourceStatuses, isRemovedPath) ? 1 : 0
    let total = 0
    for (const child of node.children ?? []) total += visit(child)
    counts.set(node.path, total)
    return total
  }
  for (const node of nodes) visit(node)
  return counts
}

/**
 * Resolve a node from the ORIGINAL tree by path. Clicks arrive from the
 * possibly search-filtered tree, but selection/queueing must cover the whole
 * real folder, not the filtered slice.
 */
export function findNodeByPath(
  nodes: readonly FileNode[],
  path: string,
): FileNode | null {
  for (const node of nodes) {
    if (node.path === path) return node
    if (node.is_dir && node.children) {
      const found = findNodeByPath(node.children, path)
      if (found) return found
    }
  }
  return null
}

function sortSourceNodes(nodes: readonly FileNode[]): FileNode[] {
  return sortFileNodes(nodes)
}

function flattenVisibleRows(
  nodes: readonly FileNode[],
  collapsed: Record<string, boolean>,
  depth = 0,
): SourceTreeRow[] {
  const rows: SourceTreeRow[] = []
  for (const node of sortSourceNodes(nodes)) {
    rows.push({ node, depth })
    if (node.is_dir && node.children && !(collapsed[node.path] ?? false)) {
      rows.push(...flattenVisibleRows(node.children, collapsed, depth + 1))
    }
  }
  return rows
}

function SourceTree({
  nodes,
  onOpen,
  onOpenExternal,
  onIngest,
  onDelete,
  onDeleteFolder,
  pendingDeletePath,
  setPendingDeletePath,
  ingestingPath,
  sourceStatuses,
  selection,
  onToggleFile,
  onToggleFolder,
  forceExpanded,
}: {
  nodes: FileNode[]
  onOpen: (node: FileNode) => void
  onOpenExternal: (node: FileNode) => void
  onIngest: (node: FileNode) => void
  onDelete: (node: FileNode) => void
  onDeleteFolder: (folder: FileNode) => void
  /** Path of the node currently in "click again to confirm" state.
   *  Lifted to the parent so only ONE button is armed at a time
   *  across the whole tree — clicking another delete arms that one
   *  and disarms the previous. */
  pendingDeletePath: string | null
  setPendingDeletePath: (path: string | null) => void
  ingestingPath: string | null
  sourceStatuses: ReadonlyMap<string, SourceIngestStatus>
  /** Selected FILE paths; folder state is derived from its children. */
  selection: ReadonlySet<string>
  onToggleFile: (path: string, selected: boolean) => void
  onToggleFolder: (folder: FileNode, selected: boolean) => void
  forceExpanded: boolean
}) {
  const { t } = useTranslation()
  const [collapsed, setCollapsed] = useState<Record<string, boolean>>({})
  const [visibleLimit, setVisibleLimit] = useState(SOURCE_TREE_INITIAL_ROWS)
  const loadMoreRef = useRef<HTMLDivElement | null>(null)
  const rows = useMemo(
    () => flattenVisibleRows(nodes, forceExpanded ? {} : collapsed),
    [collapsed, forceExpanded, nodes],
  )
  const visibleRows = rows.slice(0, visibleLimit)
  const hasMore = visibleLimit < rows.length

  useEffect(() => {
    setVisibleLimit(SOURCE_TREE_INITIAL_ROWS)
  }, [nodes])

  useEffect(() => {
    if (!hasMore) return
    const target = loadMoreRef.current
    if (!target) return

    const observer = new IntersectionObserver((entries) => {
      if (!entries.some((entry) => entry.isIntersecting)) return
      setVisibleLimit((current) => Math.min(current + SOURCE_TREE_LOAD_BATCH, rows.length))
    }, { rootMargin: "240px 0px" })

    observer.observe(target)
    return () => observer.disconnect()
  }, [hasMore, rows.length])

  const toggle = (path: string) => {
    setCollapsed((prev) => ({ ...prev, [path]: !prev[path] }))
  }

  /**
   * Two-stage delete handler. Decision logic lives in
   * `decideDeleteClick` (pure, unit-tested in
   * `sources-tree-delete.test.ts`); this wrapper just dispatches
   * the resulting action onto the React state + handler props.
   */
  const handleDeleteClick = (node: FileNode) => {
    const action = decideDeleteClick(pendingDeletePath, node)
    switch (action.kind) {
      case "arm":
        setPendingDeletePath(action.path)
        return
      case "fire-file":
        setPendingDeletePath(null)
        onDelete(action.node)
        return
      case "fire-folder":
        setPendingDeletePath(null)
        onDeleteFolder(action.node)
        return
    }
  }

  return (
    <>
      {visibleRows.map(({ node, depth }) => {
        const isPendingDelete = pendingDeletePath === node.path
        const ingestStatus = sourceStatuses.get(normalizePath(node.path)) ?? "not-ingested"
        if (node.is_dir && node.children) {
          const isCollapsed = !forceExpanded && (collapsed[node.path] ?? false)
          const folderState = folderCheckState(node, selection)
          return (
            <div key={node.path}>
              <div
                className="group flex w-full items-center gap-1 rounded-md text-sm text-muted-foreground hover:bg-accent hover:text-accent-foreground"
                style={{ paddingLeft: `${depth * 16 + 4}px` }}
              >
                <SelectionCheckbox
                  state={folderState}
                  label={node.name}
                  onToggle={() => onToggleFolder(node, folderState !== "checked")}
                />
                <button
                  onClick={() => {
                    if (!forceExpanded) toggle(node.path)
                  }}
                  className="flex flex-1 items-center gap-1.5 px-1 py-1 text-left"
                >
                  {isCollapsed ? (
                    <ChevronRight className="h-3.5 w-3.5 shrink-0" />
                  ) : (
                    <ChevronDown className="h-3.5 w-3.5 shrink-0" />
                  )}
                  <Folder className="h-4 w-4 shrink-0 text-amber-500" />
                  <span className="truncate font-medium">{node.name}</span>
                  <span className="ml-auto text-[10px] text-muted-foreground/60 shrink-0">
                    {countFiles(node.children)}
                  </span>
                </button>
                <DeleteButton
                  isPending={isPendingDelete}
                  onClick={() => handleDeleteClick(node)}
                  hint={
                    isPendingDelete
                      ? t("sources.deleteFolderConfirm", { name: node.name })
                      : t("sources.deleteFolder", { name: node.name })
                  }
                />
              </div>
            </div>
          )
        }

        const fileSelected = selection.has(normalizePath(node.path))
        return (
          <div
            key={node.path}
            className="flex w-full items-center gap-1 rounded-md px-1 py-1 text-sm text-muted-foreground transition-colors hover:bg-accent hover:text-accent-foreground"
            style={{ paddingLeft: `${depth * 16 + 4}px` }}
          >
            <SelectionCheckbox
              state={fileSelected ? "checked" : "unchecked"}
              label={node.name}
              onToggle={() => onToggleFile(normalizePath(node.path), !fileSelected)}
            />
            <button
              onClick={() => onOpen(node)}
              className="flex flex-1 items-center gap-2 truncate px-2 py-1 text-left"
            >
              <FileText className="h-4 w-4 shrink-0" />
              <span className="truncate">{node.name}</span>
              <span
                className={
                  ingestStatus === "failed"
                    ? "shrink-0 text-[10px] text-destructive"
                    : ingestStatus === "processing"
                      ? "shrink-0 text-[10px] text-primary"
                      : "shrink-0 text-[10px] text-muted-foreground"
                }
              >
                {t(`sources.ingestStatus.${ingestStatus}`)}
              </span>
            </button>
            <Button
              variant="ghost"
              size="icon"
              className="h-7 w-7 shrink-0"
              title={t("sources.openExternal")}
              aria-label={t("sources.openExternal")}
              onClick={() => onOpenExternal(node)}
            >
              <ExternalLink className="h-4 w-4" />
            </Button>
            <Button
              variant="ghost"
              size="icon"
              className="h-7 w-7 shrink-0"
              title={t("sources.ingest")}
              disabled={
                ingestingPath === node.path ||
                ingestStatus === "pending" ||
                ingestStatus === "processing"
              }
              onClick={() => onIngest(node)}
            >
              <BookOpen className="h-4 w-4" />
            </Button>
            <DeleteButton
              isPending={isPendingDelete}
              onClick={() => handleDeleteClick(node)}
              hint={
                isPendingDelete
                  ? t("sources.deleteFileConfirm", { name: node.name })
                  : t("sources.deleteFile", { name: node.name })
              }
            />
          </div>
        )
      })}
      {hasMore && (
        <div
          ref={loadMoreRef}
          className="px-3 py-2 text-center text-[11px] text-muted-foreground"
        >
          {t("sources.loadingMore")}
        </div>
      )}
    </>
  )
}

/**
 * Two-stage delete button. Default = ghost trash icon (subtle).
 * Armed = solid red "Confirm" pill with the icon — visually
 * unmistakable, so the user can't miss the second-click warning.
 *
 * Same component is used for both files and folders; the parent
 * decides which delete handler to call from the click. The pending
 * state is owned by SourceTree (lifted to its parent SourcesView)
 * so only one button is armed across the entire tree at a time.
 */
function DeleteButton({
  isPending,
  onClick,
  hint,
}: {
  isPending: boolean
  onClick: () => void
  hint: string
}) {
  const { t } = useTranslation()
  if (isPending) {
    return (
      <Button
        variant="destructive"
        size="sm"
        className="h-7 shrink-0 px-2 text-[11px] font-semibold animate-pulse"
        title={hint}
        onClick={onClick}
      >
        <Trash2 className="mr-1 h-3.5 w-3.5" />
        {t("sources.confirm")}
      </Button>
    )
  }
  return (
    <Button
      variant="ghost"
      size="icon"
      className="h-7 w-7 shrink-0 text-muted-foreground hover:text-destructive"
      title={hint}
      onClick={onClick}
    >
      <Trash2 className="h-3.5 w-3.5" />
    </Button>
  )
}
