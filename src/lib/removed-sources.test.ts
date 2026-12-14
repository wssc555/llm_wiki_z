import { beforeEach, describe, expect, it, vi } from "vitest"

const mocks = vi.hoisted(() => ({
  files: new Map<string, string>(),
  existing: new Set<string>(),
  readFile: vi.fn(),
  writeFile: vi.fn(),
  writeFileAtomic: vi.fn(),
  fileExists: vi.fn(),
  createDirectory: vi.fn(),
}))

vi.mock("@/commands/fs", () => ({
  readFile: mocks.readFile,
  writeFile: mocks.writeFile,
  writeFileAtomic: mocks.writeFileAtomic,
  fileExists: mocks.fileExists,
  createDirectory: mocks.createDirectory,
}))

import {
  REMOVED_SOURCES_VERSION,
  invalidateRemovedSourcesCache,
  isRemovedSource,
  isRemovedSourceSync,
  listRemovedSources,
  projectRelativeSourcePath,
  readRemovedSources,
  removeSources,
  removedSourceAbsolutePath,
  removedSourceKey,
  restoreSources,
} from "./removed-sources"

const PROJECT = "/project"
const LIST_PATH = `${PROJECT}/.llm-wiki/removed-sources.json`

function normalize(path: string): string {
  return path.replace(/\\/g, "/").replace(/\/+$/, "")
}

beforeEach(() => {
  invalidateRemovedSourcesCache()
  mocks.files.clear()
  mocks.existing.clear()
  mocks.readFile.mockReset()
  mocks.writeFile.mockReset()
  mocks.writeFileAtomic.mockReset()
  mocks.fileExists.mockReset()
  mocks.createDirectory.mockReset()

  mocks.readFile.mockImplementation(async (path: string) => {
    const content = mocks.files.get(normalize(path))
    if (content === undefined) throw new Error(`ENOENT: ${path}`)
    return content
  })
  // writeFileAtomic is the production write path (tmp + rename); the fake
  // store keeps the same observable behavior as the old writeFile fake.
  mocks.writeFileAtomic.mockImplementation(async (path: string, content: string) => {
    mocks.files.set(normalize(path), content)
  })
  mocks.writeFile.mockImplementation(async (path: string, content: string) => {
    mocks.files.set(normalize(path), content)
  })
  mocks.fileExists.mockImplementation(async (path: string) => {
    const key = normalize(path)
    return mocks.files.has(key) || mocks.existing.has(key)
  })
  mocks.createDirectory.mockResolvedValue(undefined)
})

describe("path helpers", () => {
  it("maps absolute paths inside the project to project-relative form", () => {
    expect(projectRelativeSourcePath(PROJECT, `${PROJECT}/raw/sources/Papers/a.pdf`))
      .toBe("raw/sources/Papers/a.pdf")
    expect(projectRelativeSourcePath(PROJECT, "raw/sources/a.pdf")).toBe("raw/sources/a.pdf")
  })

  it("rejects absolute paths owned by another project", () => {
    expect(projectRelativeSourcePath(PROJECT, "/other/raw/sources/a.pdf")).toBeNull()
  })

  it("keys are case-insensitive and accept either spelling", () => {
    expect(removedSourceKey(PROJECT, `${PROJECT}/raw/sources/Papers/A.pdf`))
      .toBe(removedSourceKey(PROJECT, "raw/sources/papers/a.pdf"))
  })

  it("rebuilds an absolute path from a stored entry", () => {
    const entry = { path: "raw/sources/Papers/a.pdf", identity: "Papers/a.pdf", removedAt: 1 }
    expect(removedSourceAbsolutePath(PROJECT, entry)).toBe(`${PROJECT}/raw/sources/Papers/a.pdf`)
  })
})

describe("removeSources / listRemovedSources", () => {
  it("persists project-relative paths with an identity and timestamp", async () => {
    const entries = await removeSources(PROJECT, [`${PROJECT}/raw/sources/Papers/a.pdf`])

    expect(entries).toHaveLength(1)
    expect(entries[0]).toMatchObject({
      path: "raw/sources/Papers/a.pdf",
      identity: "Papers/a.pdf",
    })
    expect(entries[0].removedAt).toBeGreaterThan(0)

    const persisted = JSON.parse(mocks.files.get(LIST_PATH) ?? "{}")
    expect(persisted.version).toBe(REMOVED_SOURCES_VERSION)
    expect(persisted.entries).toHaveLength(1)
  })

  it("round-trips through disk", async () => {
    await removeSources(PROJECT, ["raw/sources/a.md", "raw/sources/Books/b.pdf"])
    invalidateRemovedSourcesCache()
    const reloaded = await listRemovedSources(PROJECT)
    expect(reloaded.map((entry) => entry.path).sort())
      .toEqual(["raw/sources/Books/b.pdf", "raw/sources/a.md"])
  })

  it("is idempotent and keeps the original removal timestamp", async () => {
    const first = await removeSources(PROJECT, ["raw/sources/a.md"])
    const second = await removeSources(PROJECT, ["raw/sources/a.md", "raw/sources/b.md"])
    expect(second).toHaveLength(2)
    expect(second.find((entry) => entry.path === "raw/sources/a.md")?.removedAt)
      .toBe(first[0].removedAt)
  })

  it("serves repeat reads from the in-memory cache", async () => {
    await removeSources(PROJECT, ["raw/sources/a.md"])
    const readsAfterWrite = mocks.readFile.mock.calls.length
    await listRemovedSources(PROJECT)
    await listRemovedSources(PROJECT)
    expect(mocks.readFile.mock.calls.length).toBe(readsAfterWrite)
  })

  it("ignores paths outside the project", async () => {
    const entries = await removeSources(PROJECT, ["/elsewhere/raw/sources/a.md"])
    expect(entries).toEqual([])
    expect(mocks.files.has(LIST_PATH)).toBe(false)
  })

  it("tolerates a missing or corrupt list file", async () => {
    expect(await listRemovedSources(PROJECT)).toEqual([])

    invalidateRemovedSourcesCache()
    mocks.files.set(LIST_PATH, "{ not json }")
    expect(await readRemovedSources(PROJECT)).toEqual([])
  })

  it("drops malformed and duplicated entries while reading", async () => {
    mocks.files.set(LIST_PATH, JSON.stringify({
      version: 1,
      entries: [
        { path: "raw/sources/a.md", identity: "a.md", removedAt: 5 },
        { path: "raw/sources/a.md", identity: "a.md", removedAt: 9 },
        { path: 42 },
        null,
      ],
    }))
    const entries = await listRemovedSources(PROJECT)
    expect(entries).toHaveLength(1)
    expect(entries[0].removedAt).toBe(5)
  })
})

describe("isRemovedSource", () => {
  it("matches absolute and relative spellings, and misses unrelated files", async () => {
    await removeSources(PROJECT, ["raw/sources/a.md"])
    expect(await isRemovedSource(PROJECT, `${PROJECT}/raw/sources/a.md`)).toBe(true)
    expect(await isRemovedSource(PROJECT, "raw/sources/a.md")).toBe(true)
    expect(await isRemovedSource(PROJECT, `${PROJECT}/raw/sources/b.md`)).toBe(false)
  })

  it("sync check stays false until the list has been loaded", async () => {
    expect(isRemovedSourceSync(PROJECT, "raw/sources/a.md")).toBe(false)
    await removeSources(PROJECT, ["raw/sources/a.md"])
    expect(isRemovedSourceSync(PROJECT, "raw/sources/a.md")).toBe(true)
  })

  it("does not leak the list across projects", async () => {
    await removeSources(PROJECT, ["raw/sources/a.md"])
    expect(isRemovedSourceSync("/other", "/other/raw/sources/a.md")).toBe(false)
  })
})

describe("restoreSources", () => {
  it("removes the entry and reports it as restored when the file still exists", async () => {
    await removeSources(PROJECT, ["raw/sources/a.md", "raw/sources/b.md"])
    mocks.existing.add(`${PROJECT}/raw/sources/a.md`)

    const result = await restoreSources(PROJECT, [`${PROJECT}/raw/sources/a.md`])

    expect(result.restored.map((entry) => entry.path)).toEqual(["raw/sources/a.md"])
    expect(result.missing).toEqual([])
    expect(await listRemovedSources(PROJECT)).toEqual([
      expect.objectContaining({ path: "raw/sources/b.md" }),
    ])
  })

  it("drops entries whose file is gone and reports them as missing", async () => {
    await removeSources(PROJECT, ["raw/sources/gone.md"])

    const result = await restoreSources(PROJECT, ["raw/sources/gone.md"])

    expect(result.restored).toEqual([])
    expect(result.missing.map((entry) => entry.path)).toEqual(["raw/sources/gone.md"])
    expect(await listRemovedSources(PROJECT)).toEqual([])
    expect(JSON.parse(mocks.files.get(LIST_PATH) ?? "{}").entries).toEqual([])
  })

  it("is a no-op for paths that were never removed", async () => {
    await removeSources(PROJECT, ["raw/sources/a.md"])
    const result = await restoreSources(PROJECT, ["raw/sources/other.md"])
    expect(result.restored).toEqual([])
    expect(result.missing).toEqual([])
    expect(await listRemovedSources(PROJECT)).toHaveLength(1)
  })
})
