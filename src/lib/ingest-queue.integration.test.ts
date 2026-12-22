import { afterEach, beforeEach, describe, expect, it } from "vitest"
import { mkdtemp, readFile, readdir, rm, unlink, writeFile } from "node:fs/promises"
import { join } from "node:path"
import { tmpdir } from "node:os"
import { IngestQueueCore, type IngestTask, type QueueSnapshot } from "./ingest-queue-core"
import { readJsonSafe, writeJsonAtomic } from "./ingest-worker/atomic-json"
import type { IngestCommand } from "./ingest-worker/protocol"

// Real worker persistence replaces the retired browser filesystem mocks. A
// corrupt file must recover from backup or stop its project after quarantine.
let directory: string
let commandId = 0
const cores: IngestQueueCore[] = []

beforeEach(async () => {
  const temporaryRoot = process.env.LOCALAPPDATA ? join(process.env.LOCALAPPDATA, "Temp", "opencode") : tmpdir()
  directory = await mkdtemp(join(temporaryRoot, "ingest-queue-"))
})

afterEach(async () => {
  await Promise.all(cores.splice(0).map((core) => core.shutdown()))
  await rm(directory, { recursive: true, force: true })
})

function queue(projectId = "project-a", path = directory) {
  const file = join(path, ".llm-wiki", "ingest-queue.json")
  const core = new IngestQueueCore({ id: projectId, path }, {
    persist: (snapshot) => writeJsonAtomic(file, snapshot),
    canExecute: async () => false,
    execute: async () => { throw new Error("A blocked persistence fixture must never execute") },
  })
  cores.push(core)
  return { core, file }
}

async function apply(core: IngestQueueCore, command: IngestCommand) {
  const id = `disk-${++commandId}`
  await core.applyCommand({ commandId: id, idempotencyKey: id, ts: Date.now(), command })
}

async function enqueue(core: IngestQueueCore, sourcePath: string, folderContext = "") {
  await apply(core, { type: "enqueue", tasks: [{ sourcePath, folderContext }] })
}

async function diskSnapshot(file: string): Promise<QueueSnapshot> {
  return JSON.parse(await readFile(file, "utf8")) as QueueSnapshot
}

async function restore(core: IngestQueueCore, file: string) {
  const saved = await readJsonSafe<QueueSnapshot | IngestTask[]>(file)
  if (saved.error || saved.quarantined) throw new Error(saved.error ?? "Queue snapshot quarantined")
  core.restore(saved.value)
  return saved
}

describe("ingest queue core atomic persistence writes", () => {
  it("writes the project queue snapshot after enqueue", async () => {
    const { core, file } = queue()
    await enqueue(core, "raw/sources/a.md")
    expect(await diskSnapshot(file)).toMatchObject({ version: 1, projectId: "project-a", revision: 1, tasks: [{ sourcePath: "raw/sources/a.md", status: "pending" }] })
    expect((await diskSnapshot(file)).appliedCommandIds).toHaveLength(1)
  })

  it("deduplicates repeated pending sources on disk", async () => {
    const { core, file } = queue()
    await enqueue(core, "raw/sources/a.md")
    const id = core.snapshot().tasks[0].id
    await enqueue(core, "raw/sources/a.md", "updated context")
    expect((await diskSnapshot(file)).tasks).toMatchObject([{ id, sourcePath: "raw/sources/a.md", folderContext: "updated context" }])
    expect((await diskSnapshot(file)).tasks).toHaveLength(1)
  })

  it("persists Unicode source paths without corruption", async () => {
    const { core, file } = queue()
    await enqueue(core, "raw/sources/论文-🚀-日本語.md")
    expect((await diskSnapshot(file)).tasks[0].sourcePath).toBe("raw/sources/论文-🚀-日本語.md")
  })

  it("automatically creates the absent metadata directory and a recoverable backup", async () => {
    const { core, file } = queue()
    expect(await readdir(directory)).toEqual([])
    await enqueue(core, "a.md")
    expect(await readdir(join(directory, ".llm-wiki"))).toEqual(expect.arrayContaining(["ingest-queue.json", "ingest-queue.json.bak"]))
    expect(await diskSnapshot(`${file}.bak`)).toEqual(await diskSnapshot(file))
  })

  it("updates the same snapshot file without dropping earlier rows or leaving temporary files", async () => {
    const { core, file } = queue()
    await enqueue(core, "a.md")
    await enqueue(core, "b.md")
    const saved = await diskSnapshot(file)
    expect(saved.revision).toBe(2)
    expect(saved.tasks.map(({ sourcePath }) => sourcePath)).toEqual(["a.md", "b.md"])
    expect((await readdir(join(directory, ".llm-wiki"))).filter((name) => name.includes(".tmp-"))).toEqual([])
  })
})

describe("ingest queue core atomic persistence restoration", () => {
  it("round-trips exactly the enqueued task snapshot and command receipts", async () => {
    const original = queue()
    await enqueue(original.core, "raw/sources/a.md", "context")
    const loaded = queue()
    await restore(loaded.core, loaded.file)
    expect(loaded.core.snapshot()).toEqual(original.core.snapshot())
  })

  it("restores legacy processing rows as pending while preserving their retry state", async () => {
    const { core, file } = queue()
    await writeJsonAtomic(file, [{ id: "interrupted", sourcePath: "a.md", status: "processing", retryCount: 2, retryAt: 123 }])
    await restore(core, file)
    expect(core.snapshot().tasks).toMatchObject([{ id: "interrupted", status: "pending", retryCount: 2, retryAt: 123, projectId: "project-a" }])
  })

  it("preserves failed and cancelled rows without automatically retrying them", async () => {
    const { core, file } = queue()
    await writeJsonAtomic(file, [
      { id: "failed", sourcePath: "a.md", status: "failed", error: "keep failure", retryCount: 3 },
      { id: "cancelled", sourcePath: "b.md", status: "cancelled", retryCount: 0 },
    ])
    await restore(core, file)
    await core.kick()
    expect(core.snapshot().tasks).toMatchObject([{ status: "failed", error: "keep failure", retryCount: 3 }, { status: "cancelled" }])
  })

  it("starts with an empty queue only when no snapshot, backup or quarantine exists", async () => {
    const { core, file } = queue()
    expect(await restore(core, file)).toMatchObject({ value: null, recovered: false, quarantined: false })
    expect(core.snapshot().tasks).toEqual([])
  })

  it("recovers a torn main snapshot from its valid atomic backup", async () => {
    const original = queue()
    await enqueue(original.core, "raw/sources/recover.md")
    const expected = original.core.snapshot()
    await writeFile(original.file, '{"tasks": [', "utf8")
    const loaded = queue()
    expect(await restore(loaded.core, loaded.file)).toMatchObject({ recovered: true, quarantined: false })
    expect(loaded.core.snapshot()).toEqual(expected)
    expect(await diskSnapshot(loaded.file)).toEqual(expected)
  })

  it("recovers a missing main snapshot from its backup without losing tasks", async () => {
    const original = queue()
    await enqueue(original.core, "raw/sources/recover.md")
    await unlink(original.file)
    const loaded = queue()
    expect(await restore(loaded.core, loaded.file)).toMatchObject({ recovered: true, quarantined: false })
    expect(loaded.core.snapshot()).toEqual(original.core.snapshot())
  })

  it("quarantines corrupt JSON and refuses restoration again on the next restart", async () => {
    const { core, file } = queue()
    await enqueue(core, "a.md")
    await unlink(`${file}.bak`)
    const corrupt = '{"tasks": ['
    await writeFile(file, corrupt, "utf8")
    const before = core.snapshot()
    await expect(restore(core, file)).rejects.toThrow("quarantined")
    expect(core.snapshot()).toEqual(before)
    const quarantine = (await readdir(join(directory, ".llm-wiki"))).find((name) => name.startsWith("ingest-queue.json.corrupt-"))!
    expect(await readFile(join(directory, ".llm-wiki", quarantine), "utf8")).toBe(corrupt)
    const restart = queue()
    await expect(restore(restart.core, restart.file)).rejects.toThrow("remains quarantined")
  })

  it("refuses corrupt primary and backup snapshots instead of silently starting empty", async () => {
    const { core, file } = queue()
    await enqueue(core, "a.md")
    await writeFile(file, "invalid main", "utf8")
    await writeFile(`${file}.bak`, "invalid backup", "utf8")
    await expect(restore(core, file)).rejects.toThrow("corrupt JSON")
  })

  it("round-trips Unicode paths and folder context together", async () => {
    const original = queue()
    await enqueue(original.core, "raw/sources/你好.md", "研究背景\n日本語 / 🚀")
    const loaded = queue()
    await restore(loaded.core, loaded.file)
    expect(loaded.core.snapshot().tasks[0]).toMatchObject({ sourcePath: "raw/sources/你好.md", folderContext: "研究背景\n日本語 / 🚀" })
  })
})

describe("ingest queue core real-disk project isolation", () => {
  it("restores each project's own tasks with no selected-project state", async () => {
    const a = queue("project-a", join(directory, "a"))
    const b = queue("project-b", join(directory, "b"))
    await enqueue(a.core, "only-a.md")
    await enqueue(b.core, "only-b.md")
    const restoredA = queue("project-a", join(directory, "a"))
    const restoredB = queue("project-b", join(directory, "b"))
    await Promise.all([restore(restoredA.core, restoredA.file), restore(restoredB.core, restoredB.file)])
    expect(restoredA.core.snapshot().tasks).toMatchObject([{ projectId: "project-a", sourcePath: "only-a.md" }])
    expect(restoredB.core.snapshot().tasks).toMatchObject([{ projectId: "project-b", sourcePath: "only-b.md" }])
    expect(restoredA.core.snapshot().tasks).toHaveLength(1)
    expect(restoredB.core.snapshot().tasks).toHaveLength(1)
  })
})
