import { describe, expect, it } from "vitest"
import type { FileNode } from "@/types/wiki"
import {
  batchIngestSkippedCount,
  batchIngestTargets,
  collectUnparsedFilePaths,
  isEmptyBatchIngestPlan,
  isUnparsedStatus,
  planBatchIngest,
  type SourceIngestStatus,
} from "./source-batch-ingest"

const ROOT = "/project/raw/sources"

const path = (rel: string): string => `${ROOT}/${rel}`
const TREE: FileNode[] = [
  {
    name: "Books",
    path: `${ROOT}/Books`,
    is_dir: true,
    children: [
      { name: "a.md", path: `${ROOT}/Books/a.md`, is_dir: false },
      { name: "b.pdf", path: `${ROOT}/Books/b.pdf`, is_dir: false },
    ],
  },
  { name: "c.md", path: `${ROOT}/c.md`, is_dir: false },
]

describe("collectUnparsedFilePaths", () => {
  it("collects files that never finished extraction, depth-first", () => {
    const result = collectUnparsedFilePaths(
      TREE,
      statuses({ "Books/b.pdf": "ingested", "c.md": "done" }),
    )
    expect(result).toEqual([path("Books/a.md")])
  })

  it("treats failed and cancelled files as still unparsed", () => {
    const result = collectUnparsedFilePaths(
      TREE,
      statuses({ "Books/a.md": "failed", "Books/b.pdf": "cancelled" }),
    )
    expect(result).toEqual([path("Books/a.md"), path("Books/b.pdf"), path("c.md")])
  })

  it("excludes in-flight files and defaults missing entries to unparsed", () => {
    const result = collectUnparsedFilePaths(
      TREE,
      statuses({ "Books/a.md": "pending", "Books/b.pdf": "processing" }),
    )
    expect(result).toEqual([path("c.md")])
  })
})

describe("isUnparsedStatus", () => {
  it("keeps only statuses that still need extraction", () => {
    expect(isUnparsedStatus("not-ingested")).toBe(true)
    expect(isUnparsedStatus("failed")).toBe(true)
    expect(isUnparsedStatus("cancelled")).toBe(true)
    expect(isUnparsedStatus(undefined)).toBe(true)
    expect(isUnparsedStatus("pending")).toBe(false)
    expect(isUnparsedStatus("processing")).toBe(false)
    expect(isUnparsedStatus("ingested")).toBe(false)
    expect(isUnparsedStatus("done")).toBe(false)
  })
})

function statuses(entries: Record<string, SourceIngestStatus>): Map<string, SourceIngestStatus> {
  return new Map(Object.entries(entries).map(([rel, status]) => [path(rel), status]))
}

describe("planBatchIngest — P/R split", () => {
  it("routes not-ingested files to P and ingested files to R", () => {
    const plan = planBatchIngest({
      selectedPaths: [path("fresh.pdf"), path("done.md")],
      statuses: statuses({ "done.md": "ingested" }),
    })
    expect(plan.toIngest).toEqual([path("fresh.pdf")])
    expect(plan.toOverwrite).toEqual([path("done.md")])
    expect(isEmptyBatchIngestPlan(plan)).toBe(false)
  })

  it("accepts a missing status entry as not-ingested", () => {
    const plan = planBatchIngest({ selectedPaths: [path("a.md")], statuses: new Map() })
    expect(plan.toIngest).toEqual([path("a.md")])
  })

  it("treats failed and cancelled files as plain re-ingest, not overwrite", () => {
    const plan = planBatchIngest({
      selectedPaths: [path("failed.md"), path("cancelled.md")],
      statuses: statuses({ "failed.md": "failed", "cancelled.md": "cancelled" }),
    })
    expect(plan.toIngest).toEqual([path("failed.md"), path("cancelled.md")])
    expect(plan.toOverwrite).toEqual([])
  })

  it("keeps P before R in the queue order", () => {
    const plan = planBatchIngest({
      selectedPaths: [path("done.md"), path("fresh.md")],
      statuses: statuses({ "done.md": "ingested" }),
    })
    expect(batchIngestTargets(plan)).toEqual([path("fresh.md"), path("done.md")])
  })
})

describe("planBatchIngest — skips", () => {
  it("skips files already pending or processing in the queue", () => {
    const plan = planBatchIngest({
      selectedPaths: [path("pending.md"), path("running.md"), path("fresh.md")],
      statuses: statuses({ "pending.md": "pending", "running.md": "processing" }),
    })
    expect(plan.queued).toEqual([path("pending.md"), path("running.md")])
    expect(plan.toIngest).toEqual([path("fresh.md")])
    expect(batchIngestSkippedCount(plan)).toBe(2)
  })

  it("skips unsupported extensions", () => {
    const plan = planBatchIngest({
      selectedPaths: [path("script.py"), path("manual.md")],
      statuses: new Map(),
    })
    expect(plan.unsupported).toEqual([path("script.py")])
    expect(plan.toIngest).toEqual([path("manual.md")])
  })

  it("skips removed sources even when they are on disk and not yet ingested", () => {
    const plan = planBatchIngest({
      selectedPaths: [path("removed.md"), path("kept.md")],
      statuses: new Map(),
      isRemoved: (candidate) => candidate.endsWith("/removed.md"),
    })
    expect(plan.removed).toEqual([path("removed.md")])
    expect(plan.toIngest).toEqual([path("kept.md")])
  })

  it("skips selections that vanished from the current tree", () => {
    const plan = planBatchIngest({
      selectedPaths: [path("gone.md"), path("kept.md")],
      statuses: new Map(),
      treePaths: new Set([path("kept.md")]),
    })
    expect(plan.missing).toEqual([path("gone.md")])
    expect(plan.toIngest).toEqual([path("kept.md")])
  })

  it("checks missing before removed, removed before unsupported", () => {
    const plan = planBatchIngest({
      selectedPaths: [path("gone.py")],
      statuses: new Map(),
      treePaths: new Set(),
      isRemoved: () => true,
    })
    expect(plan.missing).toEqual([path("gone.py")])
    expect(plan.removed).toEqual([])
    expect(plan.unsupported).toEqual([])
  })

  it("ignores duplicate selection entries", () => {
    const plan = planBatchIngest({
      selectedPaths: [path("a.md"), path("a.md")],
      statuses: new Map(),
    })
    expect(plan.toIngest).toEqual([path("a.md")])
  })

  it("honours an injected ingestable predicate", () => {
    const plan = planBatchIngest({
      selectedPaths: [path("custom.bin")],
      statuses: new Map(),
      isIngestable: (candidate) => candidate.endsWith(".bin"),
    })
    expect(plan.toIngest).toEqual([path("custom.bin")])
    expect(plan.unsupported).toEqual([])
  })
})

describe("planBatchIngest — empty plans", () => {
  it("is empty when every selected file is skipped, which disables the extract button", () => {
    const plan = planBatchIngest({
      selectedPaths: [path("done.md")],
      statuses: statuses({ "done.md": "processing" }),
    })
    expect(isEmptyBatchIngestPlan(plan)).toBe(true)
    expect(batchIngestTargets(plan)).toEqual([])
  })

  it("is empty for an empty selection", () => {
    const plan = planBatchIngest({ selectedPaths: [], statuses: new Map() })
    expect(isEmptyBatchIngestPlan(plan)).toBe(true)
    expect(batchIngestSkippedCount(plan)).toBe(0)
  })
})
