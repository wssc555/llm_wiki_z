import { describe, expect, it, vi } from "vitest"
import type { FileNode } from "@/types/wiki"
import { normalizeSourceWatchConfig } from "@/lib/source-watch-config"
import {
  createScheduledImportScheduler,
  type ScheduledImportDependencies,
} from "./scheduled-import"

const project = { id: "one", path: "/projects/one" }
const config = { enabled: true, path: "/inbox", interval: 5, lastScan: null }

function setup() {
  const files = new Map<string, string>()
  const deps: ScheduledImportDependencies = {
    copyFile: vi.fn(async () => undefined),
    fileExists: vi.fn(async (path) => files.has(path)),
    getFileMd5: vi.fn(async () => "content-hash"),
    getFileModifiedTime: vi.fn(async () => 20),
    getFileSize: vi.fn(async () => 100),
    listDirectory: vi.fn(async () => [
      { name: "paper.pdf", path: "/inbox/paper.pdf", is_dir: false } as FileNode,
    ]),
    readFile: vi.fn(async (path) => files.get(path)!),
    writeFileAtomic: vi.fn(async (_project, path, content) => { files.set(path, content) }),
    loadConfig: vi.fn(async () => config),
    saveLastScan: vi.fn(async () => undefined),
    loadSourceWatchConfig: vi.fn(async () => normalizeSourceWatchConfig({})),
    isIngestableSourcePath: (path) => path.endsWith(".pdf"),
    enqueue: vi.fn(async () => ["task-one"]),
    discardTasksForSources: vi.fn(async () => undefined),
    deleteSourceFile: vi.fn(async () => undefined),
    publishStatus: vi.fn(async () => undefined),
    publishQueueUpdated: vi.fn(async () => undefined),
    now: () => 100_000,
  }
  return { deps, files, scheduler: createScheduledImportScheduler(deps) }
}

describe("headless scheduled import", () => {
  it("keeps the incremental database unchanged when enqueue throws", async () => {
    const { deps, files, scheduler } = setup()
    vi.mocked(deps.enqueue).mockRejectedValue(new Error("queue stopped"))
    await scheduler.scan(project, config)
    expect(deps.copyFile).toHaveBeenCalledOnce()
    expect(files.size).toBe(0)
    expect(scheduler.getStatus(project.id)?.lastError).toContain("queue stopped")
  })

  it("can scan again after rejecting a project-managed input path", async () => {
    const { deps, scheduler } = setup()
    await scheduler.scan(project, { ...config, path: `${project.path}/raw/sources` })
    await scheduler.scan(project, config)
    expect(deps.listDirectory).toHaveBeenCalledWith("/inbox")
    expect(deps.enqueue).toHaveBeenCalledOnce()
  })

  it("continues with readable files after one file fails to hash", async () => {
    const { deps, scheduler } = setup()
    vi.mocked(deps.listDirectory).mockResolvedValue([
      { name: "locked.pdf", path: "/inbox/locked.pdf", is_dir: false },
      { name: "paper.pdf", path: "/inbox/paper.pdf", is_dir: false },
    ])
    vi.mocked(deps.getFileMd5).mockRejectedValueOnce(new Error("sharing violation"))
    await scheduler.scan(project, config)
    expect(deps.copyFile).toHaveBeenCalledTimes(1)
    expect(deps.enqueue).toHaveBeenCalledWith(project,
      ["/projects/one/raw/sources/scheduled-import/paper.pdf"], expect.any(Object))
    expect(scheduler.getStatus(project.id)?.lastError).toContain("sharing violation")
  })

  it("retains unreadable existing source records without deleting their mirrors", async () => {
    const { deps, files, scheduler } = setup()
    const dbPath = "/projects/one/.llm-wiki/scheduled-import-db.json"
    files.set(dbPath, JSON.stringify({ version: 1, directories: {
      "/inbox": { files: { "/inbox/paper.pdf": "old-hash" }, lastScan: 10 },
    } }))
    vi.mocked(deps.getFileMd5).mockRejectedValue(new Error("sharing violation"))
    await scheduler.scan(project, config)
    expect(deps.deleteSourceFile).not.toHaveBeenCalled()
    expect(JSON.parse(files.get(dbPath)!).directories["/inbox"].files).toEqual({ "/inbox/paper.pdf": "old-hash" })
  })

  it("retains previously imported sources when project watch exclusions change", async () => {
    const { deps, files, scheduler } = setup()
    files.set("/inbox/paper.pdf", "content")
    await scheduler.scan(project, config)
    vi.mocked(deps.loadSourceWatchConfig).mockResolvedValue(normalizeSourceWatchConfig({ excludeGlobs: ["*.pdf"] }))
    await scheduler.scan(project, config)
    expect(deps.discardTasksForSources).not.toHaveBeenCalled()
    expect(deps.deleteSourceFile).not.toHaveBeenCalled()
    expect(files.get("/projects/one/.llm-wiki/scheduled-import-db.json")).toContain("paper.pdf")
  })

  it("applies each project's persisted directory and glob exclusions", async () => {
    const { deps, scheduler } = setup()
    vi.mocked(deps.loadSourceWatchConfig).mockResolvedValue(normalizeSourceWatchConfig({
      excludeDirs: ["archive"], excludeGlobs: ["*.draft.pdf"],
    }))
    vi.mocked(deps.listDirectory).mockResolvedValue([
      { name: "archive", path: "/inbox/archive", is_dir: true, children: [
        { name: "old.pdf", path: "/inbox/archive/old.pdf", is_dir: false },
      ] },
      { name: "paper.draft.pdf", path: "/inbox/paper.draft.pdf", is_dir: false },
    ])
    await scheduler.scan(project, config)
    expect(deps.loadSourceWatchConfig).toHaveBeenCalledWith(project)
    expect(deps.getFileSize).not.toHaveBeenCalled()
    expect(deps.enqueue).not.toHaveBeenCalled()
  })

  it("applies a smaller project file size limit before hashing or copying", async () => {
    const { deps, scheduler } = setup()
    vi.mocked(deps.loadSourceWatchConfig).mockResolvedValue(normalizeSourceWatchConfig({ maxFileSizeMb: 5 }))
    vi.mocked(deps.getFileSize).mockResolvedValue(6 * 1024 * 1024)
    await scheduler.scan(project, config)
    expect(deps.getFileMd5).not.toHaveBeenCalled()
    expect(deps.copyFile).not.toHaveBeenCalled()
  })

  it("updates a changed mtime without recopying identical content", async () => {
    const { deps, files, scheduler } = setup()
    await scheduler.scan(project, config)
    vi.mocked(deps.getFileModifiedTime).mockResolvedValue(40)
    await scheduler.scan(project, config)
    expect(deps.getFileMd5).toHaveBeenCalledTimes(2)
    expect(deps.copyFile).toHaveBeenCalledTimes(1)
    expect(deps.enqueue).toHaveBeenCalledTimes(1)
    expect(files.get("/projects/one/.llm-wiki/scheduled-import-db.json")).toContain('"mtime": 40')
  })

  it("copies, queues and atomically records a source without a browser", async () => {
    const { deps, files, scheduler } = setup()
    await scheduler.sweep([project])
    expect(deps.copyFile).toHaveBeenCalledWith(
      project, "/inbox/paper.pdf", "/projects/one/raw/sources/scheduled-import/paper.pdf",
    )
    expect(deps.enqueue).toHaveBeenCalledWith(project, ["/projects/one/raw/sources/scheduled-import/paper.pdf"], {
      "/projects/one/raw/sources/scheduled-import/paper.pdf": "content-hash",
    })
    const db = JSON.parse(files.get("/projects/one/.llm-wiki/scheduled-import-db.json")!)
    expect(db.directories["/inbox"].files).toEqual({ "/inbox/paper.pdf": "content-hash" })
    expect(db.directories["/inbox"].statCache).toEqual({ "/inbox/paper.pdf": { size: 100, mtime: 20 } })
    expect(deps.saveLastScan).toHaveBeenCalledWith(project, 100_000, config)
    expect(scheduler.getStatus(project.id)).toEqual({ scanning: false, lastScan: 100_000, lastError: null })
  })

  it("uses cached mtime and size to avoid hashing, copying or enqueueing twice", async () => {
    const { deps, scheduler } = setup()
    await scheduler.scan(project, config)
    await scheduler.scan(project, config)
    expect(deps.getFileMd5).toHaveBeenCalledTimes(1)
    expect(deps.copyFile).toHaveBeenCalledTimes(1)
    expect(deps.enqueue).toHaveBeenCalledTimes(1)
  })

  it("hashes an old-format database once without recopying unchanged content", async () => {
    const { deps, files, scheduler } = setup()
    files.set("/projects/one/.llm-wiki/scheduled-import-db.json", JSON.stringify({
      version: 1,
      directories: { "/inbox": { files: { "/inbox/paper.pdf": "content-hash" }, lastScan: 10 } },
    }))
    await scheduler.scan(project, config)
    expect(deps.getFileMd5).toHaveBeenCalledOnce()
    expect(deps.copyFile).not.toHaveBeenCalled()
    expect(deps.enqueue).not.toHaveBeenCalled()
  })

  it("does not mark sources imported when enqueue accepts no tasks", async () => {
    const { deps, files, scheduler } = setup()
    vi.mocked(deps.enqueue).mockResolvedValue([])
    await scheduler.scan(project, config)
    const db = JSON.parse(files.get("/projects/one/.llm-wiki/scheduled-import-db.json")!)
    expect(db.directories["/inbox"].files).toEqual({})
    expect(scheduler.getStatus(project.id)?.lastError).toContain("Queue did not accept")
    await scheduler.scan(project, config)
    expect(deps.enqueue).toHaveBeenCalledTimes(2)
  })

  it("scans projects independently when one project fails", async () => {
    const { deps, scheduler } = setup()
    const other = { id: "two", path: "/projects/two" }
    vi.mocked(deps.loadConfig).mockImplementation(async (item) => {
      if (item.id === "one") throw new Error("config unavailable")
      return config
    })
    await scheduler.sweep([project, other])
    expect(scheduler.getStatus("one")?.lastError).toContain("config unavailable")
    expect(deps.enqueue).toHaveBeenCalledWith(other, expect.any(Array), expect.any(Object))
    expect(scheduler.getStatus("two")?.lastError).toBeNull()
  })

  it("maintains independent incremental databases for two enabled projects", async () => {
    const { deps, files, scheduler } = setup()
    const other = { id: "two", path: "/projects/two" }
    await scheduler.sweep([project, other])
    expect(files.has("/projects/one/.llm-wiki/scheduled-import-db.json")).toBe(true)
    expect(files.has("/projects/two/.llm-wiki/scheduled-import-db.json")).toBe(true)
    expect(deps.enqueue).toHaveBeenCalledTimes(2)
    await scheduler.sweep([other, project])
    expect(deps.copyFile).toHaveBeenCalledTimes(2)
    expect(deps.enqueue).toHaveBeenCalledTimes(2)
    expect(scheduler.getStatus("one")?.lastError).toBeNull()
    expect(scheduler.getStatus("two")?.lastError).toBeNull()
  })

  it("retains Windows case-insensitive keys from older databases", async () => {
    const { deps, files, scheduler } = setup()
    const windowsProject = { id: "win", path: "C:/project" }
    const windowsConfig = { ...config, path: "C:/Inbox" }
    files.set("C:/project/.llm-wiki/scheduled-import-db.json", JSON.stringify({
      version: 1,
      directories: { "C:/INBOX": {
        files: { "C:/INBOX/Paper.pdf": "content-hash" },
        statCache: { "C:/INBOX/Paper.pdf": { size: 100, mtime: 20 } },
        lastScan: 10,
      } },
    }))
    vi.mocked(deps.listDirectory).mockResolvedValue([
      { name: "paper.pdf", path: "C:/Inbox/paper.pdf", is_dir: false } as FileNode,
    ])
    await scheduler.scan(windowsProject, windowsConfig)
    expect(deps.getFileMd5).not.toHaveBeenCalled()
    expect(deps.enqueue).not.toHaveBeenCalled()
    expect(deps.deleteSourceFile).not.toHaveBeenCalled()
  })

  it("coalesces scans per project while allowing another project to progress", async () => {
    const { deps, scheduler } = setup()
    let release!: (nodes: FileNode[]) => void
    vi.mocked(deps.listDirectory).mockImplementationOnce(() => new Promise((resolve) => { release = resolve }))
    const first = scheduler.scan(project, config)
    const second = scheduler.scan(project, config)
    expect(first).toBe(second)
    await scheduler.scan({ id: "two", path: "/projects/two" }, config)
    expect(deps.enqueue).toHaveBeenCalledOnce()
    release([])
    await first
  })

  it("cleans removed mirrors for projects that have no open page", async () => {
    const { deps, scheduler } = setup()
    await scheduler.scan(project, config)
    vi.mocked(deps.listDirectory).mockResolvedValue([])
    await scheduler.scan(project, config)
    const destination = "/projects/one/raw/sources/scheduled-import/paper.pdf"
    expect(deps.discardTasksForSources).toHaveBeenCalledWith(project, [destination])
    expect(deps.deleteSourceFile).toHaveBeenCalledWith(project, destination, true)
  })

  it("keeps a failed cleanup record so a future scan retries", async () => {
    const { deps, scheduler } = setup()
    await scheduler.scan(project, config)
    vi.mocked(deps.listDirectory).mockResolvedValue([])
    vi.mocked(deps.deleteSourceFile).mockRejectedValueOnce(new Error("locked"))
    await scheduler.scan(project, config)
    expect(scheduler.getStatus(project.id)?.lastError).toContain("locked")
    await scheduler.scan(project, config)
    expect(deps.deleteSourceFile).toHaveBeenCalledTimes(2)
  })

  it("does not repeat an import because an event notification fails", async () => {
    const { deps, scheduler } = setup()
    vi.mocked(deps.publishQueueUpdated!).mockRejectedValue(new Error("event unavailable"))
    await scheduler.scan(project, config)
    await scheduler.scan(project, config)
    expect(deps.enqueue).toHaveBeenCalledOnce()
    expect(scheduler.getStatus(project.id)?.lastError).toBeNull()
  })

  it("continues scanning if a status notification fails", async () => {
    const { deps, scheduler } = setup()
    vi.mocked(deps.publishStatus).mockRejectedValue(new Error("event unavailable"))
    await scheduler.scan(project, config)
    expect(deps.enqueue).toHaveBeenCalledOnce()
    expect(scheduler.getStatus(project.id)?.lastError).toBeNull()
  })

  it("passes changed content versions for stable enqueue identity", async () => {
    const { deps, scheduler } = setup()
    await scheduler.scan(project, config)
    vi.mocked(deps.getFileModifiedTime).mockResolvedValue(21)
    vi.mocked(deps.getFileMd5).mockResolvedValue("new-content")
    await scheduler.scan(project, config)
    expect(deps.enqueue).toHaveBeenLastCalledWith(project, expect.any(Array), {
      "/projects/one/raw/sources/scheduled-import/paper.pdf": "new-content",
    })
  })

  it("retries changed content after a failed copy without trusting its new stat", async () => {
    const { deps, scheduler } = setup()
    await scheduler.scan(project, config)
    vi.mocked(deps.getFileModifiedTime).mockResolvedValue(21)
    vi.mocked(deps.getFileMd5).mockResolvedValue("new-content")
    vi.mocked(deps.copyFile).mockRejectedValueOnce(new Error("destination busy"))
    await scheduler.scan(project, config)
    expect(scheduler.getStatus(project.id)?.lastError).toContain("destination busy")
    await scheduler.scan(project, config)
    expect(deps.copyFile).toHaveBeenCalledTimes(3)
    expect(deps.enqueue).toHaveBeenCalledTimes(2)
    expect(deps.enqueue).toHaveBeenLastCalledWith(project, expect.any(Array), {
      "/projects/one/raw/sources/scheduled-import/paper.pdf": "new-content",
    })
  })

  it("retains previous mirror records when a changed batch is not fully accepted", async () => {
    const { deps, files, scheduler } = setup()
    await scheduler.scan(project, config)
    vi.mocked(deps.getFileModifiedTime).mockResolvedValue(21)
    vi.mocked(deps.getFileMd5).mockResolvedValue("new-content")
    vi.mocked(deps.enqueue).mockResolvedValue([])
    await scheduler.scan(project, config)
    const db = JSON.parse(files.get("/projects/one/.llm-wiki/scheduled-import-db.json")!)
    expect(db.directories["/inbox"].files["/inbox/paper.pdf"]).toBe("content-hash")
    expect(db.directories["/inbox"].statCache["/inbox/paper.pdf"]).toBeUndefined()
    vi.mocked(deps.listDirectory).mockResolvedValue([])
    await scheduler.scan(project, config)
    expect(deps.deleteSourceFile).toHaveBeenCalledWith(project,
      "/projects/one/raw/sources/scheduled-import/paper.pdf", true)
  })

  it("supplies the scanned configuration revision to conditional completion", async () => {
    const { deps, scheduler } = setup()
    const revisionedConfig = { ...config, configRevision: 7 }
    vi.mocked(deps.listDirectory).mockImplementation(async () => {
      revisionedConfig.path = "/new-inbox"
      revisionedConfig.configRevision = 8
      return []
    })
    await scheduler.scan(project, revisionedConfig)
    expect(deps.saveLastScan).toHaveBeenCalledWith(project, 100_000, {
      ...config, configRevision: 7,
    })
  })

  it("honors due times and rejects project-owned input folders", async () => {
    const { deps, scheduler } = setup()
    vi.mocked(deps.loadConfig).mockResolvedValue({ ...config, lastScan: 99_999 })
    await scheduler.sweep([project])
    expect(deps.listDirectory).not.toHaveBeenCalled()
    await scheduler.scan(project, { ...config, path: "/projects/one/raw" })
    expect(scheduler.getStatus("one")?.lastError).toContain("external folder")
    expect(deps.listDirectory).not.toHaveBeenCalled()
  })

  it("enforces the scheduled import hard size limit", async () => {
    const { deps, scheduler } = setup()
    vi.mocked(deps.getFileSize).mockResolvedValue(101 * 1024 * 1024)
    await scheduler.scan(project, config)
    expect(deps.getFileMd5).not.toHaveBeenCalled()
    expect(deps.copyFile).not.toHaveBeenCalled()
    expect(deps.enqueue).not.toHaveBeenCalled()
  })

  it("keeps the mirror and wiki page when a previously imported file now exceeds the limit", async () => {
    const { deps, files, scheduler } = setup()
    files.set("/inbox/paper.pdf", "content")
    await scheduler.scan(project, config)
    vi.mocked(deps.getFileSize).mockResolvedValue(101 * 1024 * 1024)
    await scheduler.scan(project, config)
    expect(deps.deleteSourceFile).not.toHaveBeenCalled()
    const db = JSON.parse(files.get("/projects/one/.llm-wiki/scheduled-import-db.json")!)
    expect(db.directories["/inbox"].files["/inbox/paper.pdf"]).toBe("content-hash")
    expect(scheduler.getStatus(project.id)?.warnings?.[0]).toContain("exceeds")
  })

  it("deletes the mirror and wiki page only after the source file is really gone", async () => {
    const { deps, files, scheduler } = setup()
    files.set("/inbox/paper.pdf", "content")
    await scheduler.scan(project, config)
    files.delete("/inbox/paper.pdf")
    vi.mocked(deps.listDirectory).mockResolvedValue([])
    await scheduler.scan(project, config)
    const destination = "/projects/one/raw/sources/scheduled-import/paper.pdf"
    expect(deps.discardTasksForSources).toHaveBeenCalledWith(project, [destination])
    expect(deps.deleteSourceFile).toHaveBeenCalledWith(project, destination, true)
  })

  it("does not delete a mirror when source stat fails with 401", async () => {
    const { deps, files, scheduler } = setup()
    files.set("/inbox/paper.pdf", "content")
    await scheduler.scan(project, config)
    vi.mocked(deps.listDirectory).mockResolvedValue([])
    vi.mocked(deps.fileExists).mockImplementation(async (path) => {
      if (path === "/inbox/paper.pdf") throw new Error("HTTP 401: Unauthorized")
      return files.has(path)
    })
    await scheduler.scan(project, config)
    expect(deps.deleteSourceFile).not.toHaveBeenCalled()
    const db = JSON.parse(files.get("/projects/one/.llm-wiki/scheduled-import-db.json")!)
    expect(db.directories["/inbox"].files["/inbox/paper.pdf"]).toBe("content-hash")
    expect(scheduler.getStatus(project.id)?.lastError).toContain("HTTP 401")
  })
})
