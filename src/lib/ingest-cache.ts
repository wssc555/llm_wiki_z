import { readFile, writeFile, fileExists } from "@/commands/fs"
import { normalizePath, isAbsolutePath } from "@/lib/path-utils"

/**
 * SHA256-based ingest cache.
 * Stores hash of source file content → skips re-ingest if unchanged.
 * Cache file: .llm-wiki/ingest-cache.json
 */

interface CacheEntry {
  hash: string
  timestamp: number
  filesWritten: string[]
  /**
   * The PDF engine that produced this entry.
   *
   * Entries written before the multi-engine support existed have no engine
   * field. Those are treated as {@link LEGACY_ENGINE_ID}, which matches any
   * engine — otherwise the upgrade would silently re-parse every source in
   * every project.
   */
  engine?: string
}

interface CacheData {
  entries: Record<string, CacheEntry> // keyed by source filename
}

/** Engine id used for cache entries written before multi-engine support. */
export const LEGACY_ENGINE_ID = "legacy"

/**
 * Does a cache entry belong to the engine that is active now?
 *
 * A legacy entry (no engine recorded) matches everything — see the note on
 * {@link CacheEntry.engine}.
 */
export function cacheEntryMatchesEngine(
  entryEngine: string | undefined,
  activeEngine: string | undefined,
): boolean {
  const recorded = entryEngine ?? LEGACY_ENGINE_ID
  if (recorded === LEGACY_ENGINE_ID) return true
  return recorded === (activeEngine ?? LEGACY_ENGINE_ID)
}

async function sha256(content: string): Promise<string> {
  const encoder = new TextEncoder()
  const data = encoder.encode(content)
  const hashBuffer = await crypto.subtle.digest("SHA-256", data)
  const hashArray = Array.from(new Uint8Array(hashBuffer))
  return hashArray.map((b) => b.toString(16).padStart(2, "0")).join("")
}

function cachePath(projectPath: string): string {
  return `${normalizePath(projectPath)}/.llm-wiki/ingest-cache.json`
}

async function loadCache(projectPath: string): Promise<CacheData> {
  try {
    const raw = await readFile(cachePath(projectPath))
    return JSON.parse(raw) as CacheData
  } catch {
    return { entries: {} }
  }
}

/** Source identities with a recorded successful ingest result. */
export async function listIngestedSourceIdentities(projectPath: string): Promise<string[]> {
  const cache = await loadCache(projectPath)
  return Object.keys(cache.entries)
}

async function saveCache(projectPath: string, cache: CacheData, strict = false): Promise<void> {
  try {
    await writeFile(cachePath(projectPath), JSON.stringify(cache, null, 2))
  } catch (error) {
    if (strict) throw error
    // non-critical
  }
}

/**
 * Check if a source file has already been ingested with the same content.
 * Returns the list of previously written files if cached, or null if ingest
 * is needed.
 *
 * IMPORTANT: a cache hit is only returned if every previously-written file
 * still exists on disk. Otherwise we treat the cache as stale and fall
 * through to a full re-ingest. Historically we returned the cached list
 * blindly, which surfaced ghost entries in the activity panel — clicking
 * them gave the preview panel a missing file, and the auto-save path then
 * materialized a `[Binary file: ...]` stub at the now-empty location.
 */
export async function checkIngestCache(
  projectPath: string,
  sourceFileName: string,
  sourceContent: string,
  activeEngine?: string,
): Promise<string[] | null> {
  const cache = await loadCache(projectPath)
  const entry = cache.entries[sourceFileName]
  if (!entry) return null

  // A different engine means a different parse — the cached files were
  // produced by another extractor, so re-ingesting is required.
  if (!cacheEntryMatchesEngine(entry.engine, activeEngine)) {
    console.log(
      `[ingest-cache] cache miss for ${sourceFileName}: engine changed (${entry.engine ?? LEGACY_ENGINE_ID} -> ${activeEngine})`,
    )
    return null
  }

  const currentHash = await sha256(sourceContent)
  if (entry.hash !== currentHash) return null

  const pp = normalizePath(projectPath)
  for (const filePath of entry.filesWritten) {
    const fullPath = isAbsolutePath(filePath)
      ? normalizePath(filePath)
      : `${pp}/${filePath}`
    try {
      if (!(await fileExists(fullPath))) {
        console.log(
          `[ingest-cache] cache miss for ${sourceFileName}: ${filePath} no longer on disk`,
        )
        return null
      }
      await readFile(fullPath)
    } catch {
      // If the existence check itself fails, fall back to re-ingest —
      // safer than trusting a stale cache entry.
      return null
    }
  }

  return entry.filesWritten
}

/**
 * Save ingest result to cache after successful ingest.
 */
export async function saveIngestCache(
  projectPath: string,
  sourceFileName: string,
  sourceContent: string,
  filesWritten: string[],
  activeEngine?: string,
): Promise<void> {
  const cache = await loadCache(projectPath)
  const hash = await sha256(sourceContent)
  const newEntries = { ...cache.entries }
  newEntries[sourceFileName] = {
    hash,
    timestamp: Date.now(),
    filesWritten,
    // Record the engine so a later engine switch forces a re-parse.
    ...(activeEngine ? { engine: activeEngine } : {}),
  }
  await saveCache(projectPath, { entries: newEntries }, true)
}

/**
 * Remove a source file entry from cache (e.g., when source is deleted).
 */
export async function removeFromIngestCache(
  projectPath: string,
  sourceFileName: string,
): Promise<void> {
  const cache = await loadCache(projectPath)
  const newEntries = { ...cache.entries }
  delete newEntries[sourceFileName]
  await saveCache(projectPath, { entries: newEntries })
}

/**
 * Reset the whole cache (used by "clear all wiki data"). The file is rewritten
 * as `{ entries: {} }` rather than deleted so a later reader never has to
 * distinguish "no cache" from "empty cache".
 */
export async function clearIngestCache(projectPath: string): Promise<void> {
  await saveCache(projectPath, { entries: {} })
}

/** Move a cache entry when an unchanged source is renamed inside raw/sources. */
export async function moveIngestCacheEntry(
  projectPath: string,
  oldSourceIdentity: string,
  newSourceIdentity: string,
  movedFiles: ReadonlyMap<string, string> = new Map(),
): Promise<void> {
  const cache = await loadCache(projectPath)
  const entry = cache.entries[oldSourceIdentity]
  if (!entry || oldSourceIdentity === newSourceIdentity) return
  const migratedEntry: CacheEntry = {
    ...entry,
    filesWritten: entry.filesWritten.map((path) => movedFiles.get(path) ?? path),
  }
  const newEntries = { ...cache.entries, [newSourceIdentity]: migratedEntry }
  delete newEntries[oldSourceIdentity]
  await saveCache(projectPath, { entries: newEntries })
}
