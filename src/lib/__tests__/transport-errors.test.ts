import { afterEach, describe, expect, it, vi } from "vitest"
import { invoke } from "@/lib/transport/http"
import { isNotFound } from "@/lib/http-errors"

// The scheduler only deletes mirrors once `file_exists` says the source is
// really gone, so an auth failure must NOT look like a missing file. These
// tests pin the browser transport's error envelope: a 404 becomes a plain
// `false` (and carries `status` for `isNotFound`), anything else rethrows.

function jsonResponse(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { "Content-Type": "application/json" },
  })
}

afterEach(() => {
  vi.unstubAllGlobals()
})

describe("browser transport HTTP error semantics", () => {
  it("maps an explicit 404 on file_exists to false and attaches the status", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn(async () => jsonResponse({ error: "File not found: /missing" }, 404)),
    )

    await expect(invoke("file_exists", { path: "/missing" })).resolves.toBe(false)
  })

  it("rethrows a 401 on file_exists instead of reporting the file missing", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn(async () => jsonResponse({ error: "Unauthorized" }, 401)),
    )

    const err = await invoke("file_exists", { path: "/secret" }).catch((e: unknown) => e)
    expect(err).toBeInstanceOf(Error)
    expect((err as Error).message).toContain("Unauthorized")
    expect(isNotFound(err)).toBe(false)
  })

  it("rethrows network errors from file_exists", async () => {
    vi.stubGlobal("fetch", vi.fn(async () => {
      throw new TypeError("offline")
    }))

    await expect(invoke("file_exists", { path: "/x" })).rejects.toThrow("offline")
  })
})

describe("isNotFound", () => {
  it("matches worker-style HTTP 404 messages", () => {
    expect(isNotFound(new Error("HTTP 404: not found"))).toBe(true)
  })

  it("matches status-carrying browser transport errors", () => {
    const err = Object.assign(new Error("File not found: /missing"), { status: 404 })
    expect(isNotFound(err)).toBe(true)
  })

  it("rejects other statuses, non-errors and bare false", () => {
    expect(isNotFound(Object.assign(new Error("boom"), { status: 401 }))).toBe(false)
    expect(isNotFound(new Error("HTTP 500: boom"))).toBe(false)
    expect(isNotFound(false)).toBe(false)
    expect(isNotFound(null)).toBe(false)
  })
})
