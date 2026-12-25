import { beforeEach, describe, expect, it, vi } from "vitest"

const preprocessFile = vi.hoisted(() => vi.fn())
vi.mock("@/commands/fs", () => ({ preprocessFile }))

import { normalizeParsingConcurrency, preprocessSourceFiles } from "./source-preprocess"

describe("source preprocessing", () => {
  beforeEach(() => vi.clearAllMocks())

  it("normalizes concurrency into the supported integer range", () => {
    expect(normalizeParsingConcurrency(Number.NaN)).toBe(1)
    expect(normalizeParsingConcurrency(0)).toBe(1)
    expect(normalizeParsingConcurrency(3.9)).toBe(3)
    expect(normalizeParsingConcurrency(99)).toBe(64)
  })

  it("never exceeds the configured concurrency and de-duplicates paths", async () => {
    let active = 0
    let peak = 0
    preprocessFile.mockImplementation(async () => {
      active += 1
      peak = Math.max(peak, active)
      await new Promise((resolve) => setTimeout(resolve, 5))
      active -= 1
    })

    await preprocessSourceFiles(["a.pdf", "b.docx", "a.pdf", "c.epub", "d.org"], 2)

    expect(peak).toBe(2)
    expect(preprocessFile).toHaveBeenCalledTimes(4)
  })

  it("shares the concurrency ceiling across simultaneous batches", async () => {
    let active = 0
    let peak = 0
    preprocessFile.mockImplementation(async () => {
      active += 1
      peak = Math.max(peak, active)
      await new Promise((resolve) => setTimeout(resolve, 5))
      active -= 1
    })

    await Promise.all([
      preprocessSourceFiles(["a.pdf", "b.pdf", "c.pdf"], 2),
      preprocessSourceFiles(["d.docx", "e.docx", "f.docx"], 2),
    ])

    expect(peak).toBe(2)
  })

  it("continues after one extractor fails", async () => {
    preprocessFile.mockRejectedValueOnce(new Error("bad file")).mockResolvedValue("")
    const failures: Array<{ path: string; error: unknown }> = []
    await expect(
      preprocessSourceFiles(["bad.pdf", "good.docx"], 1, {
        onFailure: (path, error) => failures.push({ path, error }),
      }),
    ).resolves.toBeUndefined()
    expect(preprocessFile).toHaveBeenCalledTimes(2)
    expect(failures).toHaveLength(1)
    expect(failures[0].path).toBe("bad.pdf")
  })

  it("aborts the queue wait instead of waiting for a parser slot", async () => {
    // A hanging parser occupies the only slot; the queued file must give up
    // on abort without waiting for that slot, and the running one surfaces
    // its abort through the request signal (like the HTTP call would).
    preprocessFile.mockImplementation(
      (_path: string, options?: { signal?: AbortSignal }) =>
        new Promise((_, reject) => {
          options?.signal?.addEventListener("abort", () => reject(new Error("aborted")), { once: true })
        }),
    )
    const controller = new AbortController()
    const pending = preprocessSourceFiles(["busy.pdf", "later.pdf"], 1, {
      signal: controller.signal,
    })
    await Promise.resolve()
    await Promise.resolve()
    controller.abort()
    await expect(pending).resolves.toBeUndefined()
    // The second file never reached the extractor.
    expect(preprocessFile).toHaveBeenCalledTimes(1)
  })

  it("reports a wait timeout as a per-file failure", async () => {
    // AbortSignal.timeout runs on native timers, so this uses real time.
    preprocessFile.mockImplementation(
      (_path: string, options?: { signal?: AbortSignal }) =>
        new Promise((_, reject) => {
          options?.signal?.addEventListener("abort", () => reject(new Error("timeout")), { once: true })
        }),
    )
    const failures: Array<{ path: string; error: unknown }> = []
    await expect(
      preprocessSourceFiles(["slow.pdf"], 1, {
        timeoutMs: 100,
        onFailure: (path, error) => failures.push({ path, error }),
      }),
    ).resolves.toBeUndefined()
    expect(failures).toHaveLength(1)
  })
})
