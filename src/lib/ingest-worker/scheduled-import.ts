import type { FileNode, WikiProject } from "@/types/wiki"
import { isAbsolutePath, normalizePath } from "@/lib/path-utils"
import type { ScheduledImportConfig, SourceWatchConfig } from "@/stores/wiki-store"
import {
  isPathAllowedBySourceWatch,
  normalizeSourceWatchConfig,
} from "@/lib/source-watch-config"

export type ScheduledImportProject = Pick<WikiProject, "id" | "path">
export type ScheduledImportScanConfig = ScheduledImportConfig & { configRevision?: number }

export interface ScheduledImportStatus {
  scanning: boolean
  lastScan: number | null
  lastError: string | null
  /** Non-fatal notes, e.g. an already-imported source now exceeding the limit. */
  warnings?: string[]
}

export interface ScheduledImportDependencies {
  /** Mutating fs calls receive the owning project so the runtime can hold its lease. */
  copyFile(project: ScheduledImportProject, source: string, destination: string): Promise<unknown>
  fileExists(path: string): Promise<boolean>
  getFileMd5(path: string): Promise<string>
  getFileModifiedTime(path: string): Promise<number>
  getFileSize(path: string): Promise<number>
  listDirectory(path: string): Promise<FileNode[]>
  readFile(path: string): Promise<string>
  writeFileAtomic(project: ScheduledImportProject, path: string, content: string): Promise<unknown>
  loadConfig(project: ScheduledImportProject): Promise<ScheduledImportScanConfig | null>
  /** Atomically patch lastScan only if the scanned configuration is still current. */
  saveLastScan(project: ScheduledImportProject, lastScan: number, scannedConfig: Readonly<ScheduledImportScanConfig>): Promise<unknown>
  loadSourceWatchConfig(project: ScheduledImportProject): Promise<SourceWatchConfig>
  isIngestableSourcePath(path: string): boolean
  /** Versions distinguish changed content at a previously imported path. */
  enqueue(project: ScheduledImportProject, paths: string[], versions: Record<string, string>): Promise<string[]>
  discardTasksForSources(project: ScheduledImportProject, paths: string[]): Promise<unknown>
  deleteSourceFile(project: ScheduledImportProject, path: string, fileAlreadyDeleted: boolean): Promise<unknown>
  publishStatus(project: ScheduledImportProject, status: ScheduledImportStatus): Promise<unknown>
  publishQueueUpdated?(project: ScheduledImportProject): Promise<unknown>
  now?(): number
}

interface ImportStat {
  size: number
  mtime: number
}

interface ImportDb {
  files: Record<string, string>
  /**
   * Size + mtime (ms) per source path. Lets a scan reuse the recorded content
   * hash for files that did not change instead of re-reading and re-hashing
   * every file on every run. Optional and additive: databases written by
   * older builds simply lack it and fall back to hashing once.
   */
  statCache?: Record<string, ImportStat>
  lastScan: number | null
}

interface ImportDbStore {
  version: 1
  /**
   * Kept as a map for backward compatibility with early scheduled-import
   * builds. The current UI supports one watched directory per project, so
   * saveImportDb intentionally writes only the active directory key.
   */
  directories: Record<string, ImportDb>
}

const EMPTY_DB: ImportDb = {
  files: {},
  statCache: {},
  lastScan: null,
}

const DB_PATH = ".llm-wiki/scheduled-import-db.json"
const LEGACY_DB_DIR = ".llm-wiki-imported"
const SCHEDULED_IMPORT_DIR = "scheduled-import"
const MAX_SCHEDULED_IMPORT_BYTES = 100 * 1024 * 1024
const SCHEDULED_IMPORT_CONFIG_EXTENSIONS = new Set(["json", "yaml", "yml", "xml"])
const RESERVED_WINDOWS_NAMES = new Set([
  "con",
  "prn",
  "aux",
  "nul",
  "com1",
  "com2",
  "com3",
  "com4",
  "com5",
  "com6",
  "com7",
  "com8",
  "com9",
  "lpt1",
  "lpt2",
  "lpt3",
  "lpt4",
  "lpt5",
  "lpt6",
  "lpt7",
  "lpt8",
  "lpt9",
])

function emptyStore(): ImportDbStore {
  return { version: 1, directories: {} }
}

function dbFilePath(projectPath: string): string {
  return `${normalizePath(projectPath)}/${DB_PATH}`
}

function dbDirectoryKey(importPath: string): string {
  return caseFoldPath(normalizePath(importPath))
}

// Windows drive-letter and UNC paths are case-insensitive; fold them for
// comparison purposes only (never for the paths actually written to disk).
function caseFoldPath(normalized: string): string {
  return /^[A-Za-z]:\//.test(normalized) || normalized.startsWith("//")
    ? normalized.toLowerCase()
    : normalized
}

function cloneDb(db: ImportDb): ImportDb {
  return {
    files: { ...db.files },
    statCache: { ...(db.statCache ?? {}) },
    lastScan: db.lastScan,
  }
}

function isPathInside(path: string, parent: string): boolean {
  const normalizedPath = dbDirectoryKey(path)
  const normalizedParent = dbDirectoryKey(parent).replace(/\/+$/, "")
  return (
    normalizedPath === normalizedParent ||
    normalizedPath.startsWith(`${normalizedParent}/`)
  )
}

function projectSubpath(projectPath: string, relPath: string): string {
  return `${normalizePath(projectPath)}/${relPath}`
}

export function isProjectManagedScheduledImportPath(
  projectPath: string,
  importPath: string,
): boolean {
  const project = normalizePath(projectPath).replace(/\/+$/, "")
  const root = normalizePath(importPath)
  return (
    root === project ||
    isPathInside(project, root) ||
    isPathInside(root, projectSubpath(project, "raw")) ||
    isPathInside(root, projectSubpath(project, "raw/sources")) ||
    isPathInside(root, projectSubpath(project, "wiki")) ||
    isPathInside(root, projectSubpath(project, ".llm-wiki"))
  )
}

function stableSuffix(input: string): string {
  let hash = 2166136261
  for (let i = 0; i < input.length; i += 1) {
    hash ^= input.charCodeAt(i)
    hash = Math.imul(hash, 16777619)
  }
  return (hash >>> 0).toString(36).slice(0, 6)
}

function sanitizePathSegment(segment: string): string {
  let value = segment
    .replace(/[<>:"|?*\x00-\x1F]/g, "_")
    .replace(/[. ]+$/g, "")
    .trim()

  if (!value) {
    value = "_"
  }

  const stem = value.split(".")[0]?.toLowerCase() ?? value.toLowerCase()
  if (RESERVED_WINDOWS_NAMES.has(stem)) {
    value = `_${value}`
  }

  return value
}

function appendSuffixToFileName(fileName: string, suffix: string): string {
  const dot = fileName.lastIndexOf(".")
  if (dot > 0) {
    return `${fileName.slice(0, dot)}-${suffix}${fileName.slice(dot)}`
  }
  return `${fileName}-${suffix}`
}

function safeRelativePath(path: string): string {
  const normalized = normalizePath(path)
  const parts = normalized
    .split("/")
    .filter((part) => part && part !== "." && part !== "..")
  const safeParts = parts.map(sanitizePathSegment)

  if (safeParts.length === 0) {
    return "_"
  }

  const safePath = safeParts.join("/")
  if (safePath !== parts.join("/")) {
    const last = safeParts[safeParts.length - 1]
    safeParts[safeParts.length - 1] = appendSuffixToFileName(last, stableSuffix(normalized))
  }
  return safeParts.join("/")
}

export function isScheduledImportInternalPath(path: string): boolean {
  const parts = normalizePath(path).split("/")
  return parts.includes(LEGACY_DB_DIR) || parts.includes(".llm-wiki")
}

export function shouldSkipScheduledImportFile(
  projectPath: string,
  filePath: string,
): boolean {
  const path = normalizePath(filePath)
  const project = normalizePath(projectPath)

  if (isScheduledImportInternalPath(path)) {
    return true
  }

  if (isPathInside(path, projectSubpath(project, "wiki"))) {
    return true
  }

  if (isPathInside(path, projectSubpath(project, "raw/sources/.cache"))) {
    return true
  }

  const name = path.split("/").pop() ?? ""
  return name.startsWith(".")
}

export function shouldSkipScheduledImportConfigFile(path: string): boolean {
  const name = normalizePath(path).split("/").pop() ?? ""
  const ext = name.includes(".") ? name.split(".").pop()?.toLowerCase() : ""
  return Boolean(ext && SCHEDULED_IMPORT_CONFIG_EXTENSIONS.has(ext))
}

export function resolveImportPath(projectPath: string, configPath: string): string {
  const path = normalizePath(configPath || "raw/sources")
  if (isAbsolutePath(path)) {
    return path
  }
  return `${normalizePath(projectPath)}/${path}`
}

export function scheduledImportDestinationForFile(
  projectPath: string,
  importPath: string,
  file: Pick<FileNode, "path" | "name">,
): string {
  const project = normalizePath(projectPath)
  const source = normalizePath(file.path)
  const sourcesRoot = projectSubpath(project, "raw/sources")

  if (isPathInside(source, sourcesRoot)) {
    return source
  }

  const importRoot = normalizePath(importPath).replace(/\/+$/, "")
  const sourceKey = caseFoldPath(source)
  const importRootKey = caseFoldPath(importRoot)
  const relative =
    sourceKey === importRootKey || !sourceKey.startsWith(`${importRootKey}/`)
      ? file.name
      : source.slice(importRoot.length + 1)

  return `${sourcesRoot}/${SCHEDULED_IMPORT_DIR}/${safeRelativePath(relative)}`
}

function collectFiles(nodes: FileNode[]): FileNode[] {
  const files: FileNode[] = []
  for (const node of nodes) {
    if (!node.is_dir) {
      files.push(node)
    } else if (node.children) {
      files.push(...collectFiles(node.children))
    }
  }
  return files
}

function scheduledImportDestinationForSourceKey(
  projectPath: string,
  importPath: string,
  sourceKey: string,
): string {
  const name = normalizePath(sourceKey).split("/").pop() ?? "_"
  return scheduledImportDestinationForFile(projectPath, importPath, {
    name,
    path: sourceKey,
  })
}

export function createScheduledImportScheduler(deps: ScheduledImportDependencies) {
  const running = new Map<string, Promise<void>>()
  const statuses = new Map<string, ScheduledImportStatus>()
  const now = deps.now ?? Date.now
  const {
    copyFile, fileExists, getFileMd5, getFileModifiedTime, getFileSize,
    listDirectory, readFile, writeFileAtomic,
  } = deps

async function cleanupRemovedScheduledImports(
  project: ScheduledImportProject,
  importRoot: string,
  db: ImportDb,
  observedEligibleKeys: ReadonlySet<string>,
  nextDb: ImportDb,
  errors: string[],
): Promise<boolean> {
  const candidates = Object.keys(db.files).filter(
    (key) => !observedEligibleKeys.has(key) && !(key in nextDb.files),
  )
  if (candidates.length === 0) return false

  // Only a confirmed missing source (404) may delete its mirror. A transient
  // stat/auth failure or a still-existing excluded source keeps the record.
  const removedKeys: string[] = []
  for (const key of candidates) {
    let exists: boolean
    try {
      exists = await fileExists(key)
    } catch (err) {
      nextDb.files[key] = db.files[key]
      errors.push(`Failed to verify monitored source ${key}: ${String(err)}`)
      console.warn(`[scheduled-import] could not verify ${key}:`, err)
      continue
    }
    if (exists) {
      nextDb.files[key] = db.files[key]
      continue
    }
    removedKeys.push(key)
  }
  if (removedKeys.length === 0) return false

  const destinations = removedKeys.map((key) => ({
    key,
    path: scheduledImportDestinationForSourceKey(project.path, importRoot, key),
  }))
  await deps.discardTasksForSources(project, destinations.map((entry) => entry.path))

  let changed = false
  for (const destination of destinations) {
    try {
      const exists = await fileExists(destination.path)
      await deps.deleteSourceFile(project, destination.path, !exists)
      changed = true
    } catch (err) {
      // Preserve the old record so a later scan retries cleanup rather than
      // silently forgetting a stale mirror or its generated wiki pages.
      nextDb.files[destination.key] = db.files[destination.key]
      errors.push(`Failed to remove ${destination.path}: ${String(err)}`)
      console.warn(
        `[scheduled-import] failed to clean removed source ${destination.path}:`,
        err,
      )
    }
  }
  return changed
}

async function loadDbStore(projectPath: string): Promise<ImportDbStore> {
  const path = dbFilePath(projectPath)
  try {
    if (!(await fileExists(path))) {
      return emptyStore()
    }
    const content = await readFile(path)
    const parsed = JSON.parse(content) as Partial<ImportDbStore>
    if (!parsed.directories || typeof parsed.directories !== "object") {
      return emptyStore()
    }
    return {
      version: 1,
      directories: parsed.directories as Record<string, ImportDb>,
    }
  } catch (err) {
    console.warn("Failed to load scheduled import database:", err)
    return emptyStore()
  }
}

async function loadImportDb(
  projectPath: string,
  importPath: string,
): Promise<ImportDb> {
  const store = await loadDbStore(projectPath)
  const directoryKey = dbDirectoryKey(importPath)
  const db = store.directories[directoryKey] ??
    Object.entries(store.directories).find(
      ([storedKey]) => dbDirectoryKey(storedKey) === directoryKey,
    )?.[1]
  if (!db) return cloneDb(EMPTY_DB)

  // Older builds persisted Windows directory and file keys with their
  // observed casing. Normalize both levels while loading so upgrading does
  // not make the first scan treat every unchanged file as new.
  return {
    files: Object.fromEntries(
      Object.entries(db.files).map(([path, md5]) => [dbDirectoryKey(path), md5]),
    ),
    statCache: Object.fromEntries(
      Object.entries(db.statCache ?? {}).map(([path, stat]) => [dbDirectoryKey(path), stat]),
    ),
    lastScan: db.lastScan,
  }
}

async function saveImportDb(
  project: ScheduledImportProject,
  importPath: string,
  db: ImportDb,
): Promise<void> {
  const store: ImportDbStore = {
    version: 1,
    directories: {
      [dbDirectoryKey(importPath)]: cloneDb(db),
    },
  }
  await writeFileAtomic(project, dbFilePath(project.path), JSON.stringify(store, null, 2))
}

async function scanAndImport(
  project: ScheduledImportProject,
  config: ScheduledImportScanConfig,
): Promise<{ lastScan: number; lastError: string | null; warnings?: string[] }> {

  const projectPath = normalizePath(project.path)
  const importRoot = resolveImportPath(projectPath, config.path)
  if (isProjectManagedScheduledImportPath(projectPath, importRoot)) {
    console.warn(
      `[scheduled-import] skipped self-referential path "${importRoot}". Use source folder monitoring for project sources instead.`,
    )
    throw new Error(`Scheduled import requires an external folder: ${importRoot}`)
  }

    const tree = await listDirectory(importRoot)
    const sourceWatchConfig = normalizeSourceWatchConfig(
      await deps.loadSourceWatchConfig(project),
    )
    const maxFileSizeBytes = sourceWatchConfig.maxFileSizeMb * 1024 * 1024
    const db = await loadImportDb(projectPath, importRoot)
    const nextDb: ImportDb = { files: {}, lastScan: now() }
    const nextStatCache: Record<string, ImportStat> = {}
    const changedFiles: Array<{ key: string; md5: string; destPath: string }> = []
    const observedEligibleKeys = new Set<string>()
    const errors: string[] = []
    const warnings: string[] = []

    for (const file of collectFiles(tree)) {
      try {
        const sourcePath = normalizePath(file.path)
        const key = dbDirectoryKey(sourcePath)
        if (
          shouldSkipScheduledImportFile(projectPath, sourcePath) ||
          shouldSkipScheduledImportConfigFile(sourcePath) ||
          !isPathAllowedBySourceWatch(sourcePath, sourceWatchConfig) ||
          !deps.isIngestableSourcePath(sourcePath)
        ) {
          if (db.files[key]) {
            nextDb.files[key] = db.files[key]
            warnings.push(`Skipped ${sourcePath}: excluded by scheduled import filters`)
          }
          continue
        }

        const size = await getFileSize(sourcePath)
        if (size > Math.min(MAX_SCHEDULED_IMPORT_BYTES, maxFileSizeBytes)) {
          const limitMb = Math.min(100, sourceWatchConfig.maxFileSizeMb)
          console.warn(
            `[scheduled-import] skipping ${sourcePath}: ${(size / 1024 / 1024).toFixed(1)} MB exceeds ${limitMb} MB limit`,
          )
          if (db.files[key]) {
            nextDb.files[key] = db.files[key]
            warnings.push(`Skipped ${sourcePath}: exceeds ${limitMb} MB limit`)
          }
          continue
        }

        observedEligibleKeys.add(key)

        // Fast path: if size and mtime are unchanged since the last scan,
        // reuse the recorded hash instead of re-reading and re-hashing the
        // file. Files whose stat differs, including imports from older
        // builds that have no cache entry yet, are still verified by content
        // hash below.
        const cachedStat = db.statCache?.[key]
        const mtime = await getFileModifiedTime(sourcePath)
        if (cachedStat && db.files[key] && cachedStat.size === size && cachedStat.mtime === mtime) {
          nextDb.files[key] = db.files[key]
          nextStatCache[key] = cachedStat
          continue
        }

        const md5 = await getFileMd5(sourcePath)
        nextStatCache[key] = { size, mtime }

        if (db.files[key] === md5) {
          nextDb.files[key] = md5
          continue
        }

        const destPath = scheduledImportDestinationForFile(projectPath, importRoot, file)
        if (normalizePath(destPath) !== sourcePath) {
          await copyFile(project, sourcePath, destPath)
        }
        changedFiles.push({ key, md5, destPath })
      } catch (err) {
        const key = dbDirectoryKey(file.path)
        if (db.files[key]) {
          nextDb.files[key] = db.files[key]
        }
        // A new stat must never accompany the old content hash after a
        // failed copy: that pair would make the next scan skip the retry.
        delete nextStatCache[key]
        console.warn(`[scheduled-import] skipped ${file.path}:`, err)
        errors.push(`Failed to import ${file.path}: ${String(err)}`)
      }
    }

    const removedSourcesChanged = await cleanupRemovedScheduledImports(
        project,
        importRoot,
        db,
        observedEligibleKeys,
        nextDb,
        errors,
      )

    if (changedFiles.length > 0) {
      const destPaths = changedFiles.map((file) => file.destPath)
        const versions = Object.fromEntries(changedFiles.map((file) => [file.destPath, file.md5]))
        const ids = await deps.enqueue(project, destPaths, versions)
        if (ids.length === changedFiles.length) {
          for (const file of changedFiles) {
            nextDb.files[file.key] = file.md5
          }
        } else {
          console.warn("[scheduled-import] queue did not accept the full batch; changed files were not marked imported")
          errors.push("Queue did not accept the full import batch")
          for (const file of changedFiles) {
            if (db.files[file.key]) nextDb.files[file.key] = db.files[file.key]
            delete nextStatCache[file.key]
          }
        }
    }


    nextDb.statCache = nextStatCache

    await saveImportDb(project, importRoot, nextDb)

    await deps.saveLastScan(project, nextDb.lastScan!, config)

    if (removedSourcesChanged || changedFiles.some((file) => nextDb.files[file.key])) {
      await deps.publishQueueUpdated?.(project).catch((err) => {
        console.warn(`[scheduled-import] queue notification failed for ${project.id}:`, err)
      })
    }
    const lastError = errors.length > 0 ? errors.join("\n") : null
    return warnings.length > 0
      ? { lastScan: nextDb.lastScan!, lastError, warnings }
      : { lastScan: nextDb.lastScan!, lastError }
}

  async function run(project: ScheduledImportProject, config?: ScheduledImportScanConfig): Promise<void> {
    let status: ScheduledImportStatus = {
      scanning: true, lastScan: statuses.get(project.id)?.lastScan ?? null, lastError: null,
    }
    try {
      const current = config ?? await deps.loadConfig(project)
      if (!current || !current.enabled || !current.path || current.interval <= 0) return
      const scannedConfig = { ...current }
      status.lastScan = current.lastScan
      statuses.set(project.id, status)
      await deps.publishStatus(project, status).catch((err) => {
        console.warn(`[scheduled-import] status publish failed for ${project.id}:`, err)
      })
      const result = await scanAndImport(project, scannedConfig)
      status = { scanning: false, ...result }
    } catch (err) {
      status = { ...status, scanning: false, lastError: String(err) }
    } finally {
      status.scanning = false
      statuses.set(project.id, status)
      await deps.publishStatus(project, status).catch((err) => {
        console.warn(`[scheduled-import] status publish failed for ${project.id}:`, err)
      })
    }
  }

  function scan(project: ScheduledImportProject, config?: ScheduledImportScanConfig): Promise<void> {
    const existing = running.get(project.id)
    if (existing) return existing
    const promise = run(project, config).finally(() => running.delete(project.id))
    running.set(project.id, promise)
    return promise
  }

  async function sweep(projects: readonly ScheduledImportProject[]): Promise<void> {
    await Promise.all(projects.map(async (project) => {
      try {
        const config = await deps.loadConfig(project)
        if (config && isScheduledImportDue(config, now())) await scan(project, config)
      } catch (err) {
        const status = { scanning: false, lastScan: null, lastError: String(err) }
        statuses.set(project.id, status)
        await deps.publishStatus(project, status).catch(() => undefined)
      }
    }))
  }

  return { scan, sweep, getStatus: (projectId: string) => statuses.get(projectId) }
}

export function isScheduledImportDue(config: ScheduledImportConfig, now = Date.now()): boolean {
  if (!config.enabled || !config.path || config.interval <= 0) return false
  if (!config.lastScan) return true
  const intervalMs = Math.max(1, Math.min(1440, config.interval)) * 60 * 1000
  return now - config.lastScan >= intervalMs
}
