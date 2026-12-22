import { afterEach, describe, expect, it, vi } from "vitest"
import { configureWorkerClient, request, WorkerSessionExpired } from "./client"
import { pipelineContext } from "./context"
import { invoke } from "./transport"
import type { WikiState } from "@/stores/wiki-store"

afterEach(() => { vi.unstubAllGlobals() })

function configure() {
  configureWorkerClient({ serverUrl: "http://localhost:9999", token: "secret", instanceId: "worker", serverInstanceId: "server", generation: 2 })
}

describe("worker HTTP client", () => {
  it("waits for server mutations to finish when a pipeline is cancelled", async () => {
    configure()
    const controller = new AbortController()
    let finish!: (response: Response) => void
    const fetch = vi.fn((_url: string, _init: RequestInit) => new Promise<Response>((resolve) => { finish = resolve }))
    vi.stubGlobal("fetch", fetch)
    await pipelineContext.run({
      state: { project: { id: "registered-project", path: "/absolute/project" } } as WikiState,
      leaseToken: "lease", signal: controller.signal, emit() {}, activities: [], reviews: [],
    }, async () => {
      let completed = false
      const writing = request("/fs/text", { method: "POST", body: "content" }).then(() => { completed = true })
      controller.abort()
      expect(fetch.mock.calls[0][1].signal).toBeUndefined()
      expect(fetch.mock.calls[0][1].headers).toMatchObject({ "X-LLM-Wiki-Lease": "lease" })
      expect(completed).toBe(false)
      finish(new Response("{}"))
      await writing
      expect(completed).toBe(true)
    })
  })

  it("routes projectPath command wrappers using the registered project ID", async () => {
    configure()
    const fetch = vi.fn(async (_url: string) => new Response('{"count":3}', { headers: { "Content-Type": "application/json" } }))
    vi.stubGlobal("fetch", fetch)
    await pipelineContext.run({
      state: { project: { id: "registered-project", path: "/absolute/project" } } as WikiState,
      emit() {}, activities: [], reviews: [],
    }, async () => {
      expect(await invoke("vector_count_chunks", { projectPath: "/absolute/project" })).toBe(3)
      expect(fetch.mock.calls[0][0]).toBe("http://localhost:9999/api/v1/projects/registered-project/vector/count")
    })
  })

  it("treats rejected worker credentials as a terminal session failure", async () => {
    configure()
    vi.stubGlobal("fetch", vi.fn(async () => new Response("rejected", { status: 403 })))
    await expect(request("/ingest/config")).rejects.toBeInstanceOf(WorkerSessionExpired)
  })
})
