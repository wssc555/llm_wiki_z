import { beforeEach, describe, expect, it, vi } from "vitest"
import type { WikiProject } from "@/types/wiki"

const requestJson = vi.hoisted(() => vi.fn())
vi.mock("@/lib/transport/http", () => ({ requestJson }))

import {
  isProjectManagedScheduledImportPath,
  isScheduledImportDue,
  resolveImportPath,
  scanAndImport,
  scheduledImportDestinationForFile,
  shouldSkipScheduledImportConfigFile,
  shouldSkipScheduledImportFile,
} from "./scheduled-import"

const project: WikiProject = {
  id: "project-1",
  path: "/projects/wiki",
  name: "Wiki",
}

describe("scheduled import browser facade", () => {
  beforeEach(() => {
    requestJson.mockReset()
    requestJson.mockResolvedValue({ ok: true })
  })

  it("requests a worker-owned scan by resetting the persisted scan time", async () => {
    await scanAndImport(project, "/imports/inbox")

    expect(requestJson).toHaveBeenCalledWith(
      "/projects/project-1/scheduled-import/config",
      expect.objectContaining({
        method: "PUT",
        body: JSON.stringify({ path: "/imports/inbox", lastScan: null }),
      }),
    )
  })

  it("does not send a scan request for an empty path", async () => {
    await scanAndImport(project, "")

    expect(requestJson).not.toHaveBeenCalled()
  })

  it("resolves relative import paths from the project root", () => {
    expect(resolveImportPath(project.path, "../inbox")).toBe("/projects/wiki/../inbox")
  })

  it("preserves nested source paths in scheduled import destinations", () => {
    expect(scheduledImportDestinationForFile(project.path, "/imports", {
      path: "/imports/quarterly/report.md",
      name: "report.md",
    })).toBe("/projects/wiki/raw/sources/scheduled-import/quarterly/report.md")
  })

  it("does not schedule scans before the configured interval", () => {
    const lastScan = 60_000
    expect(isScheduledImportDue({ enabled: true, path: "/imports", interval: 5, lastScan }, lastScan + 299_999)).toBe(false)
    expect(isScheduledImportDue({ enabled: true, path: "/imports", interval: 5, lastScan }, lastScan + 300_000)).toBe(true)
  })

  it("rejects project-owned folders and skips internal or config files", () => {
    expect(isProjectManagedScheduledImportPath(project.path, `${project.path}/raw/sources`)).toBe(true)
    expect(shouldSkipScheduledImportFile(project.path, `${project.path}/.llm-wiki/cache.json`)).toBe(true)
    expect(shouldSkipScheduledImportConfigFile("/imports/settings.yaml")).toBe(true)
  })

  it("keeps files already inside raw sources at their original paths", () => {
    const path = `${project.path}/raw/sources/nested/paper.pdf`
    expect(scheduledImportDestinationForFile(project.path, "/imports", {
      path, name: "paper.pdf",
    })).toBe(path)
  })

  it("preserves nested paths when Windows drive and folder casing differ", () => {
    expect(scheduledImportDestinationForFile("C:/Wiki", "C:/Inbox", {
      path: "c:/inbox/nested/paper.pdf", name: "paper.pdf",
    })).toBe("C:/Wiki/raw/sources/scheduled-import/nested/paper.pdf")
  })

  it.each(["c:/wiki", "c:/WIKI/raw/sources", "C:/wiki/wiki", "c:/wiki/.llm-wiki", "C:/"])(
    "detects Windows project-managed input %s case-insensitively", (path) => {
      expect(isProjectManagedScheduledImportPath("C:/Wiki", path)).toBe(true)
    },
  )

  it("sanitizes unsafe Windows names with a stable distinguishing suffix", () => {
    const file = { name: "report?.pdf", path: "/imports/nested/report?.pdf" }
    const destination = scheduledImportDestinationForFile(project.path, "/imports", file)
    expect(destination).toMatch(/\/nested\/report_-[a-z0-9]+\.pdf$/)
    expect(scheduledImportDestinationForFile(project.path, "/imports", file)).toBe(destination)
  })

  it.each(["wiki/concepts/a.md", "raw/sources/.cache/a.txt", ".llm-wiki/state.json"])(
    "skips generated project content at %s", (path) => {
      expect(shouldSkipScheduledImportFile(project.path, `${project.path}/${path}`)).toBe(true)
    },
  )

  it.each(["json", "yaml", "yml", "xml"])("skips unattended %s configuration files", (extension) => {
    expect(shouldSkipScheduledImportConfigFile(`/imports/config.${extension}`)).toBe(true)
  })
})
