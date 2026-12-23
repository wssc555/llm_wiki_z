import { afterEach, beforeEach, describe, expect, it, vi } from "vitest"
import { HttpStore } from "@/lib/transport/http"

// HttpStore is exported for this test; no module mocking is required.

function jsonResponse(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { "Content-Type": "application/json" },
  })
}

describe("HttpStore", () => {
  beforeEach(() => {
    vi.useFakeTimers()
  })

  afterEach(() => {
    vi.useRealTimers()
    vi.unstubAllGlobals()
  })

  it("sends only local keys and explicit deletes after a failed load", async () => {
    const payloads: Record<string, unknown>[] = []
    const fetchMock = vi.fn(async (_url: string, init?: RequestInit) => {
      if ((init?.method ?? "GET") === "GET") throw new TypeError("offline")
      const payload = JSON.parse(String(init?.body ?? "{}")) as Record<string, unknown>
      payloads.push(payload)
      return jsonResponse({ ok: true, state: payload.state })
    })
    vi.stubGlobal("fetch", fetchMock)

    const store = new HttpStore()
    await store.set("local", "value")
    await store.save()

    expect(payloads).toHaveLength(1)
    expect(payloads[0]).toEqual({ state: { local: "value" }, deletes: [] })
    expect("replace" in payloads[0]).toBe(false)
  })

  it("keeps deletes queued before clear() and sends them with it", async () => {
    const serverState: Record<string, unknown> = { a: "1", b: "2" }
    let lastDeletes: string[] = []
    const fetchMock = vi.fn(async (_url: string, init?: RequestInit) => {
      if ((init?.method ?? "GET") === "GET") {
        return jsonResponse({ ok: true, state: { ...serverState } })
      }
      const payload = JSON.parse(String(init?.body ?? "{}")) as {
        state?: Record<string, unknown>
        deletes?: string[]
      }
      lastDeletes = payload.deletes ?? []
      for (const key of lastDeletes) delete serverState[key]
      Object.assign(serverState, payload.state ?? {})
      return jsonResponse({ ok: true, state: { ...serverState } })
    })
    vi.stubGlobal("fetch", fetchMock)

    const store = new HttpStore()
    await store.delete("a")
    await store.clear()
    await store.save()

    expect([...lastDeletes].sort()).toEqual(["a", "b"])
    expect(serverState).toEqual({})
  })

  it("keeps a key written by another tab when this tab deletes a different key", async () => {
    const serverState: Record<string, unknown> = { k: "v" }
    const payloads: Record<string, unknown>[] = []
    const fetchMock = vi.fn(async (_url: string, init?: RequestInit) => {
      if ((init?.method ?? "GET") === "GET") {
        return jsonResponse({ ok: true, state: { ...serverState } })
      }
      const payload = JSON.parse(String(init?.body ?? "{}")) as {
        state?: Record<string, unknown>
        deletes?: string[]
      }
      payloads.push(payload as Record<string, unknown>)
      for (const key of payload.deletes ?? []) delete serverState[key]
      Object.assign(serverState, payload.state ?? {})
      return jsonResponse({ ok: true, state: { ...serverState } })
    })
    vi.stubGlobal("fetch", fetchMock)

    const tabA = new HttpStore()
    const tabB = new HttpStore()
    await tabA.get("k")
    await tabB.get("k")

    await tabB.set("newKey", "from-b")
    await tabB.save()

    await tabA.delete("k")
    await tabA.save()

    expect(serverState).toEqual({ newKey: "from-b" })
    expect(payloads.every((payload) => !("replace" in payload))).toBe(true)
  })
})
