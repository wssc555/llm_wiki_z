import { createDirectory, fileExists, readFile, writeFileAtomic } from "@/commands/fs"
import { normalizePath } from "@/lib/path-utils"
import { sourceIdentityForPath } from "@/lib/source-identity"

/**
 * Persisted "removed sources" list.
 *
 * Removing a source from the library must NOT move or delete the real file
 * (see docs/原始资料批量操作设计文档.md §3.1). Instead the path goes into an
 * exclusion list: the tree hides it, the watcher stops auto-ingesting it, and
 * `collectIngestCandidates` skips it — while the file stays where it is and
 * can be restored later.
 *
 * Storage mirrors the ingest cache convention: `<project>/.llm-wiki/removed-sources.json`
 *
 * ```jsonc
 * {
 *   "version": 1,
 *   "entries": [
 *     { "path": "raw/sources/Papers/a.pdf", "identity": "Papers/a.pdf", "removedAt": 1765500000000 }
 *   ]
 * }
 * ```
 */
export const REMOVED_SOURCES_VERSION = 1

export interface RemovedSourceEntry {
  /** Project-relative path, e.g. `raw/sources/Papers/a.pdf`. */
  path: string
  /**
   * Source identity (relative to `raw/sources`), matching ingest-cache keys.
   * Currently written for forward compatibility only — reserved for future
   * matching against the ingest cache / source registry when paths change
   * (e.g. rename detection). Nothing reads it yet; keep it in sync anyway.
   */
  identity: string
  removedAt: number
}

interface RemovedSourcesFile {
  version: number
  entries: RemovedSourceEntry[]
}

export interface RestoreSourcesResult {
  /** Entries that were on the list and whose file still exists on disk. */
  restored: RemovedSourceEntry[]
  /** Entries whose file is gone; they were dropped from the list. */
  missing: RemovedSourceEntry[]
}

interface CacheSlot {
  entries: RemovedSourceEntry[]
  keys: Set<string>
}

/** In-memory cache, keyed by normalized (lower-cased) project path. */
const cache = new Map<string, CacheSlot>()

function projectCacheKey(projectPath: string): string {
  return normalizePath(projectPath).replace(/\/+$/, "").toLowerCase()
}

function removedSourcesPath(projectPath: string): string {
  return `${normalizePath(projectPath).replace(/\/+$/, "")}/.llm-wiki/removed-sources.json`
}

function stripTrailingSlash(path: string): string {
  return path.replace(/\/+$/, "")
}

/**
 * Project-relative form of a source path, or null when the path belongs to
 * some other project (or another absolute location) and therefore cannot be
 * represented in this project's exclusion list.
 */
export function projectRelativeSourcePath(projectPath: string, path: string): string | null {
  const pp = stripTrailingSlash(normalizePath(projectPath))
  const normalized = normalizePath(path)
  const lower = normalized.toLowerCase()
  if (lower.startsWith(`${pp.toLowerCase()}/`)) {
    return normalized.slice(pp.length + 1)
  }
  const looksAbsolute = normalized.startsWith("/") || /^[A-Za-z]:\//.test(normalized)
  if (looksAbsolute) return null
  return normalized.replace(/^\/+/, "")
}

/**
 * Stable, case-insensitive lookup key for a source path. Accepts absolute or
 * project-relative input so callers never have to normalize first.
 */
export function removedSourceKey(projectPath: string, path: string): string {
  const relative = projectRelativeSourcePath(projectPath, path)
  return (relative ?? normalizePath(path)).toLowerCase()
}

export function removedSourceAbsolutePath(projectPath: string, entry: RemovedSourceEntry): string {
  const pp = stripTrailingSlash(normalizePath(projectPath))
  return `${pp}/${normalizePath(entry.path).replace(/^\/+/, "")}`
}

function buildSlot(entries: RemovedSourceEntry[], projectPath: string): CacheSlot {
  return {
    entries,
    keys: new Set(entries.map((entry) => removedSourceKey(projectPath, entry.path))),
  }
}

function setCache(projectPath: string, entries: RemovedSourceEntry[]): CacheSlot {
  const slot = buildSlot(entries, projectPath)
  cache.set(projectCacheKey(projectPath), slot)
  return slot
}

function sanitizeEntry(raw: unknown, projectPath: string): RemovedSourceEntry | null {
  if (!raw || typeof raw !== "object") return null
  const candidate = raw as Partial<RemovedSourceEntry>
  if (typeof candidate.path !== "string") return null
  const relative = projectRelativeSourcePath(projectPath, candidate.path)
  if (!relative) return null
  const identity = typeof candidate.identity === "string" && candidate.identity.length > 0
    ? candidate.identity
    : sourceIdentityForPath(projectPath, relative)
  const removedAt = typeof candidate.removedAt === "number" && Number.isFinite(candidate.removedAt)
    ? candidate.removedAt
    : Date.now()
  return { path: relative, identity, removedAt }
}

async function readEntries(projectPath: string): Promise<RemovedSourceEntry[]> {
  let raw: string
  try {
    raw = await readFile(removedSourcesPath(projectPath))
  } catch {
    return []
  }
  let parsed: Partial<RemovedSourcesFile> | null
  try {
    parsed = JSON.parse(raw) as Partial<RemovedSourcesFile> | null
  } catch {
    return []
  }
  if (!parsed || !Array.isArray(parsed.entries)) return []
  const out: RemovedSourceEntry[] = []
  const seen = new Set<string>()
  for (const item of parsed.entries) {
    const entry = sanitizeEntry(item, projectPath)
    if (!entry) continue
    const key = removedSourceKey(projectPath, entry.path)
    if (seen.has(key)) continue
    seen.add(key)
    out.push(entry)
  }
  return out
}

async function writeEntries(projectPath: string, entries: RemovedSourceEntry[]): Promise<void> {
  const pp = stripTrailingSlash(normalizePath(projectPath))
  try {
    await createDirectory(`${pp}/.llm-wiki`)
  } catch {
    // Directory may already exist; the write below surfaces real failures.
  }
  const payload: RemovedSourcesFile = {
    version: REMOVED_SOURCES_VERSION,
    entries,
  }
  // Atomic (tmp + rename) so a crash mid-write can never leave a truncated
  // JSON behind — a corrupt file would read back as an empty list and every
  // removal entry would be silently lost.
  await writeFileAtomic(removedSourcesPath(pp), JSON.stringify(payload, null, 2))
}

/**
 * Serializes read-modify-write mutations (remove/restore) per project.
 * UI guards are separate busy flags (`batchBusy` vs `removedBusy`), so two
 * mutating flows can overlap; without this, the later write would clobber
 * the earlier one's entries (lost update).
 */
const writeChains = new Map<string, Promise<unknown>>()

function withProjectLock<T>(projectPath: string, task: () => Promise<T>): Promise<T> {
  const key = projectCacheKey(projectPath)
  const previous = writeChains.get(key) ?? Promise.resolve()
  const next = previous.then(task, task)
  writeChains.set(key, next)
  // Keep only the tail so the map does not grow unboundedly; swallow the
  // stored copy's rejection — callers observe errors via `next` itself.
  next.catch(() => {})
  next.finally(() => {
    if (writeChains.get(key) === next) writeChains.delete(key)
  })
  return next
}

/** Raw entries currently persisted on disk (bypasses the cache). */
export async function readRemovedSources(projectPath: string): Promise<RemovedSourceEntry[]> {
  return readEntries(projectPath)
}

/**
 * Removed entries for a project. Loads from disk once per project and then
 * serves the in-memory copy; call {@link invalidateRemovedSourcesCache} after
 * an out-of-band write (or when the file changed on disk).
 */
export async function listRemovedSources(projectPath: string): Promise<RemovedSourceEntry[]> {
  const cached = cache.get(projectCacheKey(projectPath))
  if (cached) return cached.entries.map((entry) => ({ ...entry }))
  const entries = await readEntries(projectPath)
  setCache(projectPath, entries)
  return entries.map((entry) => ({ ...entry }))
}

/** Alias used by callers that only need the cache warmed up before sync reads. */
export async function loadRemovedSources(projectPath: string): Promise<RemovedSourceEntry[]> {
  return listRemovedSources(projectPath)
}

/** Lookup keys for every removed source of a project. */
export async function listRemovedSourceKeys(projectPath: string): Promise<Set<string>> {
  await listRemovedSources(projectPath)
  return new Set(cache.get(projectCacheKey(projectPath))?.keys ?? [])
}

export async function isRemovedSource(projectPath: string, path: string): Promise<boolean> {
  await listRemovedSources(projectPath)
  return isRemovedSourceSync(projectPath, path)
}

/**
 * Cached (non-async) removal check. Returns false until the list has been
 * loaded once for the project — callers that need certainty must await
 * {@link loadRemovedSources} first.
 */
export function isRemovedSourceSync(projectPath: string, path: string): boolean {
  const cached = cache.get(projectCacheKey(projectPath))
  if (!cached) return false
  const relative = projectRelativeSourcePath(projectPath, path)
  if (!relative) return false
  return cached.keys.has(relative.toLowerCase())
}

/**
 * Add paths to the exclusion list. Already-listed paths keep their original
 * `removedAt` timestamp (removal is idempotent). Returns the full list.
 */
export async function removeSources(
  projectPath: string,
  paths: readonly string[],
): Promise<RemovedSourceEntry[]> {
  return withProjectLock(projectPath, async () => {
    const entries = await listRemovedSources(projectPath)
    const seen = new Set(entries.map((entry) => removedSourceKey(projectPath, entry.path)))
    const now = Date.now()
    let changed = false
    for (const path of paths) {
      const relative = projectRelativeSourcePath(projectPath, path)
      if (!relative) continue
      const key = removedSourceKey(projectPath, relative)
      if (seen.has(key)) continue
      seen.add(key)
      entries.push({
        path: relative,
        identity: sourceIdentityForPath(projectPath, relative),
        removedAt: now,
      })
      changed = true
    }
    if (changed) {
      await writeEntries(projectPath, entries)
      setCache(projectPath, entries)
    }
    return entries.map((entry) => ({ ...entry }))
  })
}

/**
 * Drop paths from the exclusion list. Entries whose backing file no longer
 * exists are reported as `missing` and removed from the list as well, so a
 * stale entry can never resurrect a phantom tree row.
 */
export async function restoreSources(
  projectPath: string,
  paths: readonly string[],
): Promise<RestoreSourcesResult> {
  return withProjectLock(projectPath, async () => {
    const targets = new Set(paths.map((path) => removedSourceKey(projectPath, path)))
    const entries = await listRemovedSources(projectPath)
    const restored: RemovedSourceEntry[] = []
    const missing: RemovedSourceEntry[] = []
    const kept: RemovedSourceEntry[] = []
    let changed = false

    for (const entry of entries) {
      if (!targets.has(removedSourceKey(projectPath, entry.path))) {
        kept.push(entry)
        continue
      }
      changed = true
      let exists = false
      try {
        exists = await fileExists(removedSourceAbsolutePath(projectPath, entry))
      } catch {
        exists = false
      }
      if (exists) restored.push(entry)
      else missing.push(entry)
    }

    if (changed) {
      await writeEntries(projectPath, kept)
      setCache(projectPath, kept)
    }
    return { restored, missing }
  })
}

/** Drop the in-memory copy for one project, or for every project. */
export function invalidateRemovedSourcesCache(projectPath?: string): void {
  if (!projectPath) {
    cache.clear()
    return
  }
  cache.delete(projectCacheKey(projectPath))
}
