import { afterEach, describe, expect, it, vi } from "vitest"

// The client index cache must not let an in-flight request repopulate a
// cache that was cleared (or mutated) while the request was on the wire.
vi.mock("@/commands/fs", () => ({
  readWikiPagesIndex: vi.fn(),
  forgetWikiPagesIndexInFlight: vi.fn(),
}))

import {
  clearWikiPagesIndexCache,
  getCachedWikiPages,
  invalidateAndRefreshWikiPagesIndex,
  refreshWikiPagesIndex,
} from "@/lib/wiki-pages-index-cache"
import { readWikiPagesIndex } from "@/commands/fs"
import type { WikiPagesIndexEntry } from "@/commands/fs"

const readWikiPagesIndexMock = vi.mocked(readWikiPagesIndex)

function entry(path: string, mtimeNs = 1, size = 10): WikiPagesIndexEntry {
  return { path, head: `# ${path}`, mtimeNs, size }
}

afterEach(() => {
  clearWikiPagesIndexCache()
  vi.restoreAllMocks()
})

describe("wiki-pages-index-cache invalidation", () => {
  it("an in-flight refresh may not repopulate a cleared cache", async () => {
    const first = deferred<WikiPagesIndexEntry[]>()
    readWikiPagesIndexMock.mockReturnValueOnce(first.promise)
    const pending = refreshWikiPagesIndex("p1")

    clearWikiPagesIndexCache("p1")

    first.resolve([entry("wiki/a.md")])
    await pending
    // The stale response resolved after the clear: the cache stays empty.
    expect(getCachedWikiPages("p1")).toBeNull()
  })

  it("a completed refresh populates the cache until it is cleared", async () => {
    readWikiPagesIndexMock.mockResolvedValue([entry("wiki/a.md")])
    const pages = await refreshWikiPagesIndex("p1")
    expect(pages).toHaveLength(1)
    expect(getCachedWikiPages("p1")).toHaveLength(1)

    clearWikiPagesIndexCache("p1")
    expect(getCachedWikiPages("p1")).toBeNull()
  })

  it("a mutation invalidation discards the stale in-flight response", async () => {
    const stale = deferred<WikiPagesIndexEntry[]>()
    readWikiPagesIndexMock.mockReturnValueOnce(stale.promise)
    const staleRequest = refreshWikiPagesIndex("p1")

    // invalidateAndRefreshWikiPagesIndex bumps the generation; emulate the
    // new request without touching the module's private in-flight map.
    const fresh = deferred<WikiPagesIndexEntry[]>()
    readWikiPagesIndexMock.mockReturnValueOnce(fresh.promise)
    void invalidateAndRefreshWikiPagesIndex("p1")

    stale.resolve([entry("wiki/stale.md")])
    await staleRequest
    fresh.resolve([entry("wiki/fresh.md")])
    await Promise.resolve()
    expect(getCachedWikiPages("p1")?.map((page) => page.path)).toEqual(["wiki/fresh.md"])
  })
})

function deferred<T>() {
  let resolve!: (value: T | PromiseLike<T>) => void
  let reject!: (reason?: unknown) => void
  const promise = new Promise<T>((done, fail) => { resolve = done; reject = fail })
  return { promise, resolve, reject }
}
