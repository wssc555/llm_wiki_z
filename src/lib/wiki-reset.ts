import { deleteFile, fileExists, listDirectory } from "@/commands/fs"
import { normalizePath } from "@/lib/path-utils"
import { clearIngestCache } from "@/lib/ingest-cache"
import { clearChunkVectorTable, getEmbeddingCount } from "@/lib/embedding"
import { cascadeDeleteWikiPagesWithRefs } from "@/lib/wiki-page-delete"
import { cancelAllTasks, getQueue, removeTasks } from "@/lib/ingest-queue"
import { invoke } from "@/lib/transport"
import type { FileNode } from "@/types/wiki"

/**
 * "Clear all data" — a full wiki reset that keeps the raw sources and the
 * project settings (design doc §3.2 / §5.4).
 *
 * Deleted: every page under `wiki/` (entities, concepts, sources, synthesis,
 * chat-written pages), `wiki/media`, chunk embeddings, the ingest cache and
 * the parsed-source caches. `wiki/index.md` is regenerated afterwards.
 *
 * Kept: `raw/sources/**`, `raw/parsed` inputs, the removed-sources list,
 * project settings, and `wiki/log.md` (append-only audit trail).
 */
export interface ProjectWikiDataStats {
  pages: number
  mediaDirs: number
  vectors: number
}

export interface ClearProjectWikiDataOptions {
  /** Needed to rebuild `index.md`; skipped when omitted. */
  projectId?: string
  /** Cancel pending/processing ingest tasks first (default true). */
  cancelQueue?: boolean
  /**
   * Also drop stopped (failed/cancelled) queue tasks after cancelling
   * (default true). Their "retry" affordance would otherwise re-run ingest
   * into the freshly cleared wiki and rebuild pages the user just erased.
   */
  dropStoppedTasks?: boolean
  /** Regenerate `wiki/index.md` through the backend command (default true). */
  rebuildIndex?: boolean
}

export interface ClearProjectWikiDataResult {
  deletedPages: number
  deletedMedia: number
  parsedCacheCleared: boolean
  clearedVectors: boolean
  cancelledTasks: number
  removedStoppedTasks: number
  indexRebuilt: boolean
}

/** Pages that are bookkeeping rather than derived wiki content. */
const PRESERVED_PAGE_NAMES = new Set(["log.md"])

function projectRoot(projectPath: string): string {
  return normalizePath(projectPath).replace(/\/+$/, "")
}

function flattenFiles(nodes: readonly FileNode[]): FileNode[] {
  const out: FileNode[] = []
  const walk = (items: readonly FileNode[]): void => {
    for (const item of items) {
      if (item.is_dir) {
        walk(item.children ?? [])
      } else {
        out.push(item)
      }
    }
  }
  walk(nodes)
  return out
}

async function listTree(path: string): Promise<FileNode[]> {
  try {
    return await listDirectory(path, true)
  } catch {
    return []
  }
}

function deletableWikiPages(nodes: readonly FileNode[]): FileNode[] {
  return flattenFiles(nodes).filter(
    (file) =>
      file.name.toLowerCase().endsWith(".md") &&
      !PRESERVED_PAGE_NAMES.has(file.name.toLowerCase()),
  )
}

/** Counts shown in the destructive confirmation dialog. */
export async function getProjectWikiDataStats(
  projectPath: string,
): Promise<ProjectWikiDataStats> {
  const pp = projectRoot(projectPath)
  const wikiTree = await listTree(`${pp}/wiki`)
  const mediaTree = await listTree(`${pp}/wiki/media`)
  const vectors = await getEmbeddingCount(pp).catch(() => 0)
  return {
    pages: deletableWikiPages(wikiTree).length,
    mediaDirs: mediaTree.filter((node) => node.is_dir).length,
    vectors,
  }
}

async function removeTreeIfExists(path: string): Promise<boolean> {
  try {
    if (!(await fileExists(path))) return false
    await deleteFile(path)
    return true
  } catch (err) {
    console.warn(`[wiki-reset] failed to remove ${path}:`, err)
    return false
  }
}

async function rebuildIndex(projectId: string | undefined): Promise<boolean> {
  if (!projectId) return false
  try {
    await invoke<{ pages: number; groups: number }>("rebuild_wiki_index", { projectId })
    return true
  } catch (err) {
    console.warn("[wiki-reset] failed to rebuild wiki index:", err)
    return false
  }
}

export async function clearProjectWikiData(
  projectPath: string,
  options: ClearProjectWikiDataOptions = {},
): Promise<ClearProjectWikiDataResult> {
  const pp = projectRoot(projectPath)
  const result: ClearProjectWikiDataResult = {
    deletedPages: 0,
    deletedMedia: 0,
    parsedCacheCleared: false,
    clearedVectors: false,
    cancelledTasks: 0,
    removedStoppedTasks: 0,
    indexRebuilt: false,
  }

  // 1. Stop the queue first: a task that finishes after the sweep would write
  //    fresh pages back into the wiki we just emptied.
  if (options.cancelQueue !== false) {
    try {
      result.cancelledTasks = await cancelAllTasks()
    } catch (err) {
      console.warn("[wiki-reset] failed to cancel ingest tasks:", err)
    }
    // 1b. Purge stopped tasks as well: a retained cancelled/failed row keeps
    //     its retry button, which would resurrect pages into the clean wiki.
    //     Tasks with a live run are skipped by removeTasks — safe best-effort.
    if (options.dropStoppedTasks !== false) {
      try {
        const stoppedIds = getQueue()
          .filter((task) => task.status === "failed" || task.status === "cancelled")
          .map((task) => task.id)
        if (stoppedIds.length > 0) {
          result.removedStoppedTasks = await removeTasks(stoppedIds)
        }
      } catch (err) {
        console.warn("[wiki-reset] failed to drop stopped ingest tasks:", err)
      }
    }
  }

  // 2. Delete every wiki page through the cascade so cross-page references,
  //    embeddings and per-source media go with them.
  const wikiTree = await listTree(`${pp}/wiki`)
  const pages = deletableWikiPages(wikiTree).map((file) => file.path)
  if (pages.length > 0) {
    try {
      const cascade = await cascadeDeleteWikiPagesWithRefs(pp, pages)
      result.deletedPages = cascade.deletedPaths.length
    } catch (err) {
      console.warn("[wiki-reset] failed to cascade-delete wiki pages:", err)
    }
  }

  // 3. Sweep remaining media (entity/concept media is not owned by a source
  //    page, so the per-page cascade does not reach all of it).
  const mediaTree = await listTree(`${pp}/wiki/media`)
  result.deletedMedia = mediaTree.filter((node) => node.is_dir).length
  await removeTreeIfExists(`${pp}/wiki/media`)

  // 4. Drop both embedding generations plus the ingest/parse caches.
  try {
    await clearChunkVectorTable(pp)
    result.clearedVectors = true
  } catch (err) {
    console.warn("[wiki-reset] failed to clear the chunk vector table:", err)
  }
  try {
    await clearIngestCache(pp)
  } catch (err) {
    console.warn("[wiki-reset] failed to clear the ingest cache:", err)
  }
  const parsedRemoved = await removeTreeIfExists(`${pp}/raw/parsed`)
  const parseCacheRemoved = await removeTreeIfExists(`${pp}/raw/sources/.cache`)
  result.parsedCacheCleared = parsedRemoved || parseCacheRemoved

  // 5. Rebuild the index from scratch (it is now empty).
  if (options.rebuildIndex !== false) {
    result.indexRebuilt = await rebuildIndex(options.projectId ?? undefined)
  }

  return result
}
