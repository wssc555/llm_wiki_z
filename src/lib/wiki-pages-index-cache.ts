import * as fsCommands from "@/commands/fs"
import { parseWikiPageInfo, type WikiPageInfo } from "@/lib/knowledge-pages"

type WikiPagesIndexEntry = fsCommands.WikiPagesIndexEntry

interface ParsedEntry {
  fingerprint: string
  head: string
  info: WikiPageInfo
}

interface ProjectPagesCache {
  pages: WikiPageInfo[]
  parsed: Map<string, ParsedEntry>
}

const cache = new Map<string, ProjectPagesCache>()
const inFlight = new Map<string, Promise<WikiPageInfo[]>>()
const generations = new Map<string, number>()

function fingerprintOf(entry: WikiPagesIndexEntry): string {
  if (entry.mtimeNs !== undefined || entry.size !== undefined) {
    return `${entry.mtimeNs ?? ""}:${entry.size ?? ""}`
  }
  return ""
}

function parseEntries(
  projectId: string,
  entries: readonly WikiPagesIndexEntry[],
): WikiPageInfo[] {
  const previous = cache.get(projectId)?.parsed ?? new Map<string, ParsedEntry>()
  const parsed = new Map<string, ParsedEntry>()
  const pages: WikiPageInfo[] = []
  for (const entry of entries) {
    const fileName = entry.path.split("/").pop() ?? entry.path
    const fingerprint = fingerprintOf(entry)
    const cached = previous.get(entry.path)
    let info: WikiPageInfo
    if (cached && (fingerprint ? cached.fingerprint === fingerprint : cached.head === entry.head)) {
      info = cached.info
    } else {
      try {
        info = parseWikiPageInfo(entry.path, fileName, entry.head)
      } catch {
        info = {
          path: entry.path,
          title: fileName.replace(".md", "").replace(/-/g, " "),
          type: "other",
          tags: [],
          sources: [],
        }
      }
    }
    parsed.set(entry.path, { fingerprint, head: entry.head, info })
    pages.push(info)
  }
  cache.set(projectId, { pages, parsed })
  return pages
}

/** Synchronous cache hit so the sidebar can paint before validation finishes. */
export function getCachedWikiPages(projectId: string): WikiPageInfo[] | null {
  return cache.get(projectId)?.pages ?? null
}

/** Fetch page heads, reusing parsed metadata for unchanged fingerprints. */
export function refreshWikiPagesIndex(projectId: string): Promise<WikiPageInfo[]> {
  const pending = inFlight.get(projectId)
  if (pending) return pending
  const generation = generations.get(projectId) ?? 0
  const request = fsCommands.readWikiPagesIndex(projectId)
    .then((entries) => {
      // A mutation invalidated this request while it was in flight; do not
      // let the stale response overwrite the newer project cache.
      if ((generations.get(projectId) ?? 0) !== generation) {
        return cache.get(projectId)?.pages ?? []
      }
      return parseEntries(projectId, entries)
    })
    .finally(() => {
      if (inFlight.get(projectId) === request) inFlight.delete(projectId)
    })
  inFlight.set(projectId, request)
  return request
}

/** Force a fresh network parse after a mutation; bypasses the stale in-flight request. */
export function invalidateAndRefreshWikiPagesIndex(projectId: string): Promise<WikiPageInfo[]> {
  cache.delete(projectId)
  generations.set(projectId, (generations.get(projectId) ?? 0) + 1)
  inFlight.delete(projectId)
  fsCommands.forgetWikiPagesIndexInFlight?.(projectId)
  return refreshWikiPagesIndex(projectId)
}

export function clearWikiPagesIndexCache(projectId?: string): void {
  if (projectId) {
    cache.delete(projectId)
    inFlight.delete(projectId)
    // Bump instead of delete: an in-flight refresh captured the old
    // generation and must not repopulate the cleared cache on return.
    generations.set(projectId, (generations.get(projectId) ?? 0) + 1)
    fsCommands.forgetWikiPagesIndexInFlight?.(projectId)
    return
  }
  const knownProjects = new Set([...cache.keys(), ...inFlight.keys(), ...generations.keys()])
  cache.clear()
  inFlight.clear()
  for (const id of knownProjects) {
    generations.set(id, (generations.get(id) ?? 0) + 1)
    fsCommands.forgetWikiPagesIndexInFlight?.(id)
  }
  // The fs-layer in-flight map is project-keyed; forget all known projects.
}
