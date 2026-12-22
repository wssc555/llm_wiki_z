import { beforeEach, describe, expect, it, vi } from "vitest"
import type { WikiProject } from "@/types/wiki"

const requestJson = vi.hoisted(() => vi.fn())
vi.mock("@/lib/transport/http", () => ({ requestJson }))

import {
  getScheduledImportStatus,
  loadScheduledImportConfig,
  saveScheduledImportConfig,
  scanAndImport,
  startScheduledImport,
  stopScheduledImport,
} from "@/lib/scheduled-import"

describe("scheduled import browser adapter", () => {
  beforeEach(() => { requestJson.mockReset().mockResolvedValue({}) })

  it("loads config and status through the project APIs", async () => {
    requestJson.mockResolvedValueOnce({ config: { enabled: true } })
    expect(await loadScheduledImportConfig("id/one")).toEqual({ enabled: true })
    expect(requestJson).toHaveBeenLastCalledWith("/projects/id%2Fone/scheduled-import/config")
    requestJson.mockResolvedValueOnce({ status: { scanning: false } })
    expect(await getScheduledImportStatus("one")).toEqual({ scanning: false })
  })

  it("saves config and requests a scan without traversing files", async () => {
    await saveScheduledImportConfig("one", { enabled: true })
    expect(requestJson).toHaveBeenLastCalledWith("/projects/one/scheduled-import/config", {
      method: "PUT", headers: { "Content-Type": "application/json" }, body: '{"enabled":true}',
    })
    await scanAndImport({ id: "one" } as WikiProject, "/inbox")
    expect(JSON.parse(requestJson.mock.lastCall![1].body)).toEqual({ path: "/inbox", lastScan: null })
  })

  it("does not stop server scanning on browser project navigation", () => {
    const config = { enabled: true, path: "/inbox", interval: 5, lastScan: null }
    startScheduledImport({ id: "one" } as WikiProject, config)
    stopScheduledImport()
    expect(requestJson).not.toHaveBeenCalled()
  })
})
