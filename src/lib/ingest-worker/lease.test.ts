import { describe, expect, it, vi } from "vitest"
import { acquireProjectLease } from "./lease"
import { postJson } from "./client"

vi.mock("./client", () => ({
  workerIdentity: () => ({ instanceId: "worker", generation: 1 }),
  postJson: vi.fn(async (_path: string, _body: unknown, method?: string) => method === "DELETE" ? {} : { token: "lease-token" }),
}))

describe("shared project leases", () => {
  it("keeps the project leased until every concurrent task drains", async () => {
    vi.mocked(postJson).mockClear()
    const [first, second] = await Promise.all([acquireProjectLease("parallel"), acquireProjectLease("parallel")])
    expect(first.token).toBe(second.token)
    expect(postJson).toHaveBeenCalledTimes(1)
    await first.release()
    expect(postJson).toHaveBeenCalledTimes(1)
    await second.release()
    expect(postJson).toHaveBeenLastCalledWith("/projects/parallel/ingest/lease", { token: "lease-token" }, "DELETE")
    await second.release()
    expect(postJson).toHaveBeenCalledTimes(2)
  })

  it("waits for an in-flight release before acquiring the next lease", async () => {
    vi.mocked(postJson).mockClear()
    const first = await acquireProjectLease("release-race")
    let finishDelete!: () => void
    vi.mocked(postJson).mockImplementationOnce(async () => {
      await new Promise<void>((resolve) => { finishDelete = resolve })
      return {} as never
    })
    const releasing = first.release()
    let acquired = false
    const next = acquireProjectLease("release-race").then((lease) => { acquired = true; return lease })
    await vi.waitFor(() => expect(finishDelete).toBeTypeOf("function"))
    expect(acquired).toBe(false)
    finishDelete()
    await releasing
    const second = await next
    expect(acquired).toBe(true)
    await second.release()
    expect(postJson).toHaveBeenCalledTimes(4)
  })
})
