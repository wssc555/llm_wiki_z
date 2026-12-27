import { beforeEach, describe, expect, it, vi } from "vitest"

const mocks = vi.hoisted(() => ({
  deleteFile: vi.fn(),
  fileExists: vi.fn(),
  listDirectory: vi.fn(),
  clearChunkVectorTable: vi.fn(),
  getEmbeddingCount: vi.fn(),
  clearIngestCache: vi.fn(),
  cascadeDeleteWikiPagesWithRefs: vi.fn(),
  cancelAllTasks: vi.fn(),
  getQueue: vi.fn(),
  removeTasks: vi.fn(),
  invoke: vi.fn(),
}))

vi.mock("@/commands/fs", () => ({
  deleteFile: mocks.deleteFile,
  fileExists: mocks.fileExists,
  listDirectory: mocks.listDirectory,
}))
vi.mock("@/lib/embedding", () => ({
  clearChunkVectorTable: mocks.clearChunkVectorTable,
  getEmbeddingCount: mocks.getEmbeddingCount,
}))
vi.mock("@/lib/ingest-cache", () => ({
  clearIngestCache: mocks.clearIngestCache,
}))
vi.mock("@/lib/wiki-page-delete", () => ({
  cascadeDeleteWikiPagesWithRefs: mocks.cascadeDeleteWikiPagesWithRefs,
}))
vi.mock("@/lib/ingest-queue", () => ({
  cancelAllTasks: mocks.cancelAllTasks,
  getQueue: mocks.getQueue,
  removeTasks: mocks.removeTasks,
}))
vi.mock("@/lib/transport", () => ({
  invoke: mocks.invoke,
}))

import { clearProjectWikiData, getProjectWikiDataStats } from "./wiki-reset"

const PROJECT = "/project"
const PROJECT_ID = "p-1"

const WIKI_TREE = [
  { name: "index.md", path: `${PROJECT}/wiki/index.md`, is_dir: false },
  { name: "log.md", path: `${PROJECT}/wiki/log.md`, is_dir: false },
  {
    name: "entities",
    path: `${PROJECT}/wiki/entities`,
    is_dir: true,
    children: [{ name: "a.md", path: `${PROJECT}/wiki/entities/a.md`, is_dir: false }],
  },
  {
    name: "concepts",
    path: `${PROJECT}/wiki/concepts`,
    is_dir: true,
    children: [{ name: "b.md", path: `${PROJECT}/wiki/concepts/b.md`, is_dir: false }],
  },
  {
    name: "media",
    path: `${PROJECT}/wiki/media`,
    is_dir: true,
    children: [
      { name: "a", path: `${PROJECT}/wiki/media/a`, is_dir: true },
      { name: "b", path: `${PROJECT}/wiki/media/b`, is_dir: true },
    ],
  },
]

const MEDIA_TREE = [
  { name: "a", path: `${PROJECT}/wiki/media/a`, is_dir: true },
  { name: "b", path: `${PROJECT}/wiki/media/b`, is_dir: true },
]

beforeEach(() => {
  vi.clearAllMocks()

  mocks.listDirectory.mockImplementation(async (path: string) => {
    if (path === `${PROJECT}/wiki`) return WIKI_TREE
    if (path === `${PROJECT}/wiki/media`) return MEDIA_TREE
    throw new Error(`ENOENT: ${path}`)
  })
  mocks.fileExists.mockResolvedValue(true)
  mocks.deleteFile.mockResolvedValue(undefined)
  mocks.clearChunkVectorTable.mockResolvedValue(undefined)
  mocks.getEmbeddingCount.mockResolvedValue(7)
  mocks.clearIngestCache.mockResolvedValue(undefined)
  mocks.cascadeDeleteWikiPagesWithRefs.mockImplementation(
    async (_pp: string, paths: readonly string[]) => ({ deletedPaths: [...paths], rewrittenFiles: 0 }),
  )
  mocks.cancelAllTasks.mockResolvedValue(3)
  mocks.getQueue.mockReturnValue([])
  mocks.removeTasks.mockResolvedValue(0)
  mocks.invoke.mockResolvedValue({ pages: 2, groups: 1 })
})

describe("getProjectWikiDataStats", () => {
  it("counts wiki pages (excluding log.md), media directories and vectors", async () => {
    const stats = await getProjectWikiDataStats(PROJECT)
    expect(stats).toEqual({ pages: 3, mediaDirs: 2, vectors: 7 })
  })

  it("degrades to zeros when the project has no wiki yet", async () => {
    mocks.listDirectory.mockRejectedValue(new Error("ENOENT"))
    mocks.getEmbeddingCount.mockResolvedValue(0)
    expect(await getProjectWikiDataStats(PROJECT)).toEqual({ pages: 0, mediaDirs: 0, vectors: 0 })
  })
})

describe("clearProjectWikiData", () => {
  it("cancels the queue before touching the wiki", async () => {
    await clearProjectWikiData(PROJECT, { projectId: PROJECT_ID })
    expect(mocks.cancelAllTasks).toHaveBeenCalledTimes(1)
    expect(mocks.cancelAllTasks.mock.invocationCallOrder[0])
      .toBeLessThan(mocks.cascadeDeleteWikiPagesWithRefs.mock.invocationCallOrder[0])
  })

  it("does not touch files when the worker cannot confirm cancellation", async () => {
    mocks.cancelAllTasks.mockRejectedValue(new Error("worker offline"))
    await expect(clearProjectWikiData(PROJECT, { projectId: PROJECT_ID })).rejects.toThrow("worker offline")
    expect(mocks.deleteFile).not.toHaveBeenCalled()
    expect(mocks.cascadeDeleteWikiPagesWithRefs).not.toHaveBeenCalled()
  })

  it("deletes every page except the append-only log", async () => {
    await clearProjectWikiData(PROJECT, { projectId: PROJECT_ID })
    const [pp, paths] = mocks.cascadeDeleteWikiPagesWithRefs.mock.calls[0]
    expect(pp).toBe(PROJECT)
    expect(paths).toEqual([
      `${PROJECT}/wiki/index.md`,
      `${PROJECT}/wiki/entities/a.md`,
      `${PROJECT}/wiki/concepts/b.md`,
    ])
    expect(paths).not.toContain(`${PROJECT}/wiki/log.md`)
  })

  it("clears media, vectors, ingest and parsed caches, then rebuilds the index", async () => {
    const result = await clearProjectWikiData(PROJECT, { projectId: PROJECT_ID })

    expect(mocks.deleteFile).toHaveBeenCalledWith(`${PROJECT}/wiki/media`)
    expect(mocks.deleteFile).toHaveBeenCalledWith(`${PROJECT}/raw/parsed`)
    expect(mocks.deleteFile).toHaveBeenCalledWith(`${PROJECT}/raw/sources/.cache`)
    expect(mocks.clearChunkVectorTable).toHaveBeenCalledWith(PROJECT)
    expect(mocks.clearIngestCache).toHaveBeenCalledWith(PROJECT)
    expect(mocks.invoke).toHaveBeenCalledWith("rebuild_wiki_index", { projectId: PROJECT_ID })

    expect(result).toEqual({
      deletedPages: 3,
      deletedMedia: 2,
      parsedCacheCleared: true,
      clearedVectors: true,
      cancelledTasks: 3,
      removedStoppedTasks: 0,
      indexRebuilt: true,
    })
  })

  it("skips the queue cancellation when asked to", async () => {
    const result = await clearProjectWikiData(PROJECT, { projectId: PROJECT_ID, cancelQueue: false })
    expect(mocks.cancelAllTasks).not.toHaveBeenCalled()
    expect(mocks.removeTasks).not.toHaveBeenCalled()
    expect(result.cancelledTasks).toBe(0)
    expect(result.removedStoppedTasks).toBe(0)
  })

  it("drops stopped (failed/cancelled) tasks so no stale retry writes pages back", async () => {
    mocks.getQueue.mockReturnValue([
      { id: "t1", kind: "ingest", status: "cancelled" },
      { id: "t2", kind: "ingest", status: "failed" },
      { id: "t3", kind: "ingest", status: "pending" },
      { id: "t4", kind: "dedup-merge", status: "failed" },
    ])
    mocks.removeTasks.mockResolvedValue(2)

    const result = await clearProjectWikiData(PROJECT, { projectId: PROJECT_ID })

    // Only stopped tasks are removed, and only after the queue was cancelled.
    expect(mocks.removeTasks).toHaveBeenCalledWith(["t1", "t2"])
    expect(mocks.cancelAllTasks.mock.invocationCallOrder[0])
      .toBeLessThan(mocks.removeTasks.mock.invocationCallOrder[0])
    expect(result.removedStoppedTasks).toBe(2)
  })

  it("keeps stopped tasks when dropStoppedTasks is disabled", async () => {
    await clearProjectWikiData(PROJECT, { projectId: PROJECT_ID, dropStoppedTasks: false })
    expect(mocks.getQueue).not.toHaveBeenCalled()
    expect(mocks.removeTasks).not.toHaveBeenCalled()
  })

  it("cannot rebuild the index without a project id", async () => {
    const result = await clearProjectWikiData(PROJECT)
    expect(mocks.invoke).not.toHaveBeenCalled()
    expect(result.indexRebuilt).toBe(false)
  })

  it("stays best-effort when files or caches cannot be removed", async () => {
    mocks.deleteFile.mockRejectedValue(new Error("EPERM"))
    mocks.clearChunkVectorTable.mockRejectedValue(new Error("lancedb down"))
    mocks.clearIngestCache.mockRejectedValue(new Error("disk full"))
    mocks.invoke.mockRejectedValue(new Error("server error"))
    mocks.cascadeDeleteWikiPagesWithRefs.mockRejectedValue(new Error("locked"))

    const result = await clearProjectWikiData(PROJECT, { projectId: PROJECT_ID })

    expect(result.deletedPages).toBe(0)
    expect(result.parsedCacheCleared).toBe(false)
    expect(result.clearedVectors).toBe(false)
    expect(result.indexRebuilt).toBe(false)
  })

  it("does not delete anything that is already absent", async () => {
    mocks.fileExists.mockResolvedValue(false)
    mocks.listDirectory.mockRejectedValue(new Error("ENOENT"))

    const result = await clearProjectWikiData(PROJECT, { projectId: PROJECT_ID })

    expect(mocks.deleteFile).not.toHaveBeenCalled()
    expect(result.deletedPages).toBe(0)
    expect(result.deletedMedia).toBe(0)
    expect(result.parsedCacheCleared).toBe(false)
  })
})
