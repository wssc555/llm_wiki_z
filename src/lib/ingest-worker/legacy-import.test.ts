import { mkdtemp, mkdir, readFile, rm, stat, writeFile } from "node:fs/promises"
import { tmpdir } from "node:os"
import { join } from "node:path"
import { afterEach, beforeEach, describe, expect, it } from "vitest"
import { loadLegacyDedupQueue, mergeLegacySnapshot } from "./legacy-import"

let directory: string

beforeEach(async () => {
  directory = await mkdtemp(join(tmpdir(), "llm-wiki-legacy-dedup-"))
  await mkdir(join(directory, ".llm-wiki"), { recursive: true })
})

afterEach(async () => {
  await rm(directory, { recursive: true, force: true })
})

function legacyFile(): string {
  return join(directory, ".llm-wiki", "dedup-queue.json")
}

const legacyTask = (id: string, status: string, slugs = ["a", "b"]) => ({
  id,
  projectId: "project-a",
  group: { slugs, confidence: "high", reason: "same topic" },
  canonicalSlug: slugs[0],
  status,
  addedAt: 10,
  error: null,
  retryCount: 0,
})

describe("legacy dedup queue import", () => {
  it("migrates non-done tasks with held=true and renames the old file", async () => {
    await writeFile(legacyFile(), JSON.stringify([
      legacyTask("pending", "pending"),
      legacyTask("interrupted", "processing", ["c", "d"]),
      legacyTask("failed", "failed", ["e", "f"]),
      legacyTask("done", "done", ["g", "h"]),
      { id: "invalid", group: { slugs: [] }, canonicalSlug: "x", status: "pending" },
    ]), "utf8")

    const imported = await loadLegacyDedupQueue(directory, null, () => 100)
    expect(imported).not.toBeNull()
    expect(imported!.tasks).toMatchObject([
      {
        id: "pending", kind: "dedup-merge", status: "pending", held: true,
        payload: { group: { slugs: ["a", "b"] }, canonicalSlug: "a" },
      },
      {
        id: "interrupted", kind: "dedup-merge", status: "pending", held: true,
        payload: { group: { slugs: ["c", "d"] }, canonicalSlug: "c" },
      },
      {
        id: "failed", kind: "dedup-merge", status: "failed", held: true,
        payload: { group: { slugs: ["e", "f"] }, canonicalSlug: "e" },
      },
    ])
    expect(imported!.tasks).toHaveLength(3)

    await imported!.markMigrated()
    await expect(stat(legacyFile())).rejects.toThrow()
    expect(JSON.parse(await readFile(`${legacyFile()}.migrated`, "utf8"))).toHaveLength(5)

    // Second restore must not re-import the already-migrated file.
    expect(await loadLegacyDedupQueue(directory, null)).toBeNull()
  })

  it("skips import when the snapshot already contains dedup-merge tasks", async () => {
    await writeFile(legacyFile(), JSON.stringify([legacyTask("pending", "pending")]), "utf8")
    const snapshot = {
      version: 2,
      tasks: [{
        id: "migrated",
        projectId: "project-a",
        kind: "dedup-merge",
        payload: { group: { slugs: ["x", "y"], confidence: "high", reason: "" }, canonicalSlug: "x" },
        status: "pending",
        addedAt: 1,
        error: null,
        retryCount: 0,
        held: true,
      }],
    }
    expect(await loadLegacyDedupQueue(directory, snapshot)).toBeNull()
    expect(await readFile(legacyFile(), "utf8")).toContain("pending")
  })

  it("ignores missing, corrupt and non-array files without throwing", async () => {
    expect(await loadLegacyDedupQueue(directory, null)).toBeNull()
    await writeFile(legacyFile(), "{broken", "utf8")
    expect(await loadLegacyDedupQueue(directory, null)).toBeNull()
    await writeFile(legacyFile(), JSON.stringify({ tasks: [] }), "utf8")
    expect(await loadLegacyDedupQueue(directory, null)).toBeNull()
  })

  it("appends migrated tasks to legacy array and v2 object snapshots", () => {
    const migrated = [{ id: "new", kind: "dedup-merge", payload: {}, status: "pending", held: true }]
    expect(mergeLegacySnapshot(null, migrated)).toEqual({ tasks: migrated })
    expect(mergeLegacySnapshot([{ id: "old" }], migrated)).toEqual({ tasks: [{ id: "old" }, ...migrated] })
    expect(mergeLegacySnapshot({ version: 2, revision: 3, tasks: [{ id: "old" }] }, migrated)).toEqual({
      version: 2, revision: 3, tasks: [{ id: "old" }, ...migrated],
    })
    expect(mergeLegacySnapshot({ tasks: [] }, [])).toEqual({ tasks: [] })
  })
})
