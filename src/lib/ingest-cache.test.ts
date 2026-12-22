import { describe, it, expect, beforeEach, vi } from "vitest"

// Mock fs so the tests don't touch real disk.
vi.mock("@/commands/fs", () => ({
  readFile: vi.fn(),
  writeFile: vi.fn(),
  fileExists: vi.fn(),
}))

import { checkIngestCache, saveIngestCache, cacheEntryMatchesEngine } from "./ingest-cache"
import { readFile, writeFile, fileExists } from "@/commands/fs"

const mockReadFile = vi.mocked(readFile)
const mockWriteFile = vi.mocked(writeFile)
const mockFileExists = vi.mocked(fileExists)

beforeEach(() => {
  mockReadFile.mockReset()
  mockWriteFile.mockReset()
  mockFileExists.mockReset()
  mockWriteFile.mockResolvedValue(undefined as unknown as void)
})

describe("ingest-cache — checkIngestCache", () => {
  it("returns null when no entry exists", async () => {
    mockReadFile.mockResolvedValue(JSON.stringify({ entries: {} }))
    const result = await checkIngestCache("/project", "foo.pdf", "content")
    expect(result).toBeNull()
  })

  it("returns cached filesWritten when hash matches AND all files exist", async () => {
    // Pre-seed cache with a hash matching "hello".
    // We compute the expected hash by running saveIngestCache first in
    // a controlled round-trip, then feeding the same JSON back in.
    let persisted = ""
    mockReadFile.mockImplementation(async () => persisted || JSON.stringify({ entries: {} }))
    mockWriteFile.mockImplementation(async (_p: string, c: string) => {
      persisted = c
    })
    await saveIngestCache("/project", "foo.pdf", "hello", [
      "wiki/sources/foo.md",
      "wiki/entities/bar.md",
    ])

    mockFileExists.mockResolvedValue(true)
    const result = await checkIngestCache("/project", "foo.pdf", "hello")
    expect(result).toEqual(["wiki/sources/foo.md", "wiki/entities/bar.md"])
  })

  it("returns null when hash matches but a cached file no longer exists on disk", async () => {
    // Prime cache, then simulate user deleting one of the written files.
    let persisted = ""
    mockReadFile.mockImplementation(async () => persisted || JSON.stringify({ entries: {} }))
    mockWriteFile.mockImplementation(async (_p: string, c: string) => {
      persisted = c
    })
    await saveIngestCache("/project", "foo.pdf", "hello", [
      "wiki/sources/foo.md",
      "wiki/entities/bar.md",
    ])

    // wiki/entities/bar.md has been deleted since the cache was written.
    mockFileExists.mockImplementation(async (p: string) => {
      return !p.includes("entities/bar.md")
    })

    const result = await checkIngestCache("/project", "foo.pdf", "hello")
    expect(result).toBeNull()
  })

  it("returns null when the content hash no longer matches (cache stale on content change)", async () => {
    let persisted = ""
    mockReadFile.mockImplementation(async () => persisted || JSON.stringify({ entries: {} }))
    mockWriteFile.mockImplementation(async (_p: string, c: string) => {
      persisted = c
    })
    await saveIngestCache("/project", "foo.pdf", "hello", ["wiki/sources/foo.md"])

    const result = await checkIngestCache("/project", "foo.pdf", "different content")
    expect(result).toBeNull()
  })

  it("returns null if fileExists itself throws (safer to re-ingest than to trust)", async () => {
    let persisted = ""
    mockReadFile.mockImplementation(async () => persisted || JSON.stringify({ entries: {} }))
    mockWriteFile.mockImplementation(async (_p: string, c: string) => {
      persisted = c
    })
    await saveIngestCache("/project", "foo.pdf", "hello", ["wiki/sources/foo.md"])

    mockFileExists.mockRejectedValue(new Error("stat failed"))

    const result = await checkIngestCache("/project", "foo.pdf", "hello")
    expect(result).toBeNull()
  })

  it("rejects a cached target replaced by a directory", async () => {
    const cache = JSON.stringify({ entries: { "foo.pdf": {
      hash: await hashOf("hello"), timestamp: 0, filesWritten: ["wiki/sources/foo.md"],
    } } })
    mockFileExists.mockResolvedValue(true)
    mockReadFile.mockImplementation(async (path) => {
      if (path.endsWith("foo.md")) throw new Error("EISDIR")
      return cache
    })
    expect(await checkIngestCache("/project", "foo.pdf", "hello")).toBeNull()
  })

  it("propagates failure to persist a successful cache commit", async () => {
    mockReadFile.mockResolvedValue(JSON.stringify({ entries: {} }))
    mockWriteFile.mockRejectedValueOnce(new Error("cache storage unavailable"))
    await expect(saveIngestCache("/project", "foo.pdf", "hello", ["wiki/sources/foo.md"]))
      .rejects.toThrow("cache storage unavailable")
  })
})

describe("ingest-cache — engine scoping", () => {
  /** Round-trip helper: persists the cache in memory and reads it back. */
  function seededCache() {
    let persisted = ""
    mockReadFile.mockImplementation(async () => persisted || JSON.stringify({ entries: {} }))
    mockWriteFile.mockImplementation(async (_p: string, c: string) => {
      persisted = c
    })
    mockFileExists.mockResolvedValue(true)
    return () => persisted
  }

  it("records the engine that produced the entry", async () => {
    const persisted = seededCache()
    await saveIngestCache("/project", "foo.pdf", "hello", ["wiki/sources/foo.md"], "docling")
    expect(JSON.parse(persisted()).entries["foo.pdf"].engine).toBe("docling")
  })

  it("returns null when the active engine differs from the cached one", async () => {
    seededCache()
    await saveIngestCache("/project", "foo.pdf", "hello", ["wiki/sources/foo.md"], "docling")
    const result = await checkIngestCache("/project", "foo.pdf", "hello", "pymupdf")
    expect(result).toBeNull()
  })

  it("returns the cached files when the engine is unchanged", async () => {
    seededCache()
    await saveIngestCache("/project", "foo.pdf", "hello", ["wiki/sources/foo.md"], "docling")
    const result = await checkIngestCache("/project", "foo.pdf", "hello", "docling")
    expect(result).toEqual(["wiki/sources/foo.md"])
  })

  it("treats a legacy entry (no engine field) as matching any engine", async () => {
    let persisted = JSON.stringify({
      entries: {
        "foo.pdf": {
          hash: await hashOf("hello"),
          timestamp: 0,
          filesWritten: ["wiki/sources/foo.md"],
        },
      },
    })
    mockReadFile.mockImplementation(async () => persisted)
    mockFileExists.mockResolvedValue(true)

    // The upgrade must not re-parse every source in every project.
    expect(await checkIngestCache("/project", "foo.pdf", "hello", "docling")).toEqual([
      "wiki/sources/foo.md",
    ])
    expect(await checkIngestCache("/project", "foo.pdf", "hello", "pdfium")).toEqual([
      "wiki/sources/foo.md",
    ])
  })
})

describe("ingest-cache — cacheEntryMatchesEngine", () => {
  it("matches a legacy entry against every engine", () => {
    expect(cacheEntryMatchesEngine(undefined, "docling")).toBe(true)
    expect(cacheEntryMatchesEngine(undefined, undefined)).toBe(true)
  })

  it("matches only the recorded engine", () => {
    expect(cacheEntryMatchesEngine("docling", "docling")).toBe(true)
    expect(cacheEntryMatchesEngine("docling", "marker")).toBe(false)
    expect(cacheEntryMatchesEngine("docling", undefined)).toBe(false)
  })
})

/** SHA-256 of a string, matching the cache's own hashing. */
async function hashOf(content: string): Promise<string> {
  const data = new TextEncoder().encode(content)
  const digest = await crypto.subtle.digest("SHA-256", data)
  return Array.from(new Uint8Array(digest))
    .map((b) => b.toString(16).padStart(2, "0"))
    .join("")
}
