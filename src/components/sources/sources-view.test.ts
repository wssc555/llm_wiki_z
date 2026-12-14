import { describe, expect, it } from "vitest"
import { dirname, join } from "node:path"
import { fileURLToPath } from "node:url"
import { readFileSync } from "node:fs"
import type { FileNode } from "@/types/wiki"
import {
  collectIngestCandidates,
  countIngestCandidatesByFolder,
  filterSourceTreeByQuery,
  findNodeByPath,
  summarizeImportOutcome,
  type SourceIngestStatus,
} from "./sources-view"

const TREE: FileNode[] = [
  {
    name: "Books",
    path: "/project/raw/sources/Books",
    is_dir: true,
    children: [
      { name: "BookA.md", path: "/project/raw/sources/Books/BookA.md", is_dir: false },
      { name: "三阶段治疗模型.pdf", path: "/project/raw/sources/Books/三阶段治疗模型.pdf", is_dir: false },
    ],
  },
  { name: "notes.txt", path: "/project/raw/sources/notes.txt", is_dir: false },
]

describe("filterSourceTreeByQuery", () => {
  it("keeps parent folders while removing non-matching siblings", () => {
    const result = filterSourceTreeByQuery(TREE, "booka")
    expect(result).toHaveLength(1)
    expect(result[0].name).toBe("Books")
    expect(result[0].children?.map((node) => node.name)).toEqual(["BookA.md"])
  })

  it("matches Unicode names and normalized path segments", () => {
    expect(filterSourceTreeByQuery(TREE, "治疗模型")[0].children?.[0].name)
      .toBe("三阶段治疗模型.pdf")
    expect(filterSourceTreeByQuery(TREE, "BOOKS")).toEqual([TREE[0]])
  })

  it("returns a new top-level array for an empty query without mutating nodes", () => {
    const result = filterSourceTreeByQuery(TREE, "  ")
    expect(result).toEqual(TREE)
    expect(result).not.toBe(TREE)
  })

  it("returns an empty tree when no source matches", () => {
    expect(filterSourceTreeByQuery(TREE, "missing source")).toEqual([])
  })
})

describe("summarizeImportOutcome", () => {
  it("stays silent when every selected file was imported", () => {
    expect(
      summarizeImportOutcome({ imported: ["/project/raw/sources/a.md"], skipped: [] }, null),
    ).toBeNull()
  })

  it("reports which files were left out of a partial import", () => {
    expect(
      summarizeImportOutcome(
        {
          imported: ["/project/raw/sources/a.md"],
          skipped: [{ name: "審查資料範例.pdf", reason: "too-large", detail: "142.8 MB" }],
        },
        null,
      ),
    ).toEqual({
      importedCount: 1,
      skipped: [{ name: "審查資料範例.pdf", reason: "too-large", detail: "142.8 MB" }],
      error: null,
    })
  })

  it("surfaces a thrown import error that today only reaches the console", () => {
    expect(
      summarizeImportOutcome(null, new Error("Cannot import the project folder")),
    ).toEqual({
      importedCount: 0,
      skipped: [],
      error: "Cannot import the project folder",
    })
  })

  it("reports nothing imported when the picker yielded no usable file", () => {
    expect(
      summarizeImportOutcome({ imported: [], skipped: [{ name: "a.py", reason: "unsupported-type" }] }, null),
    ).toEqual({
      importedCount: 0,
      skipped: [{ name: "a.py", reason: "unsupported-type" }],
      error: null,
    })
  })
})

const BATCH_TREE: FileNode[] = [
  {
    name: "Papers",
    path: "/project/raw/sources/Papers",
    is_dir: true,
    children: [
      { name: "a.pdf", path: "/project/raw/sources/Papers/a.pdf", is_dir: false },
      { name: "b.md", path: "/project/raw/sources/Papers/b.md", is_dir: false },
      {
        name: "nested",
        path: "/project/raw/sources/Papers/nested",
        is_dir: true,
        children: [
          { name: "c.docx", path: "/project/raw/sources/Papers/nested/c.docx", is_dir: false },
          { name: "d.py", path: "/project/raw/sources/Papers/nested/d.py", is_dir: false },
        ],
      },
    ],
  },
  { name: "notes.txt", path: "/project/raw/sources/notes.txt", is_dir: false },
  { name: "config.yaml", path: "/project/raw/sources/config.yaml", is_dir: false },
]

function statusesFor(entries: Array<[string, SourceIngestStatus]>): Map<string, SourceIngestStatus> {
  return new Map(entries)
}

describe("collectIngestCandidates", () => {
  it("returns every not-yet-ingested ingestable file when nothing is queued", () => {
    const files = collectIngestCandidates(BATCH_TREE, statusesFor([]))
    expect(files.map((file) => file.name).sort()).toEqual([
      "a.pdf", "b.md", "c.docx", "config.yaml", "notes.txt",
    ])
  })

  it("skips ingested, in-flight and failed sources — the queue owns retries", () => {
    const statuses = statusesFor([
      ["/project/raw/sources/Papers/a.pdf", "ingested"],
      ["/project/raw/sources/Papers/b.md", "processing"],
      ["/project/raw/sources/notes.txt", "pending"],
      ["/project/raw/sources/Papers/nested/c.docx", "failed"],
    ])
    const files = collectIngestCandidates(BATCH_TREE, statuses)
    expect(files.map((file) => file.name)).toEqual(["config.yaml"])
  })

  it("drops non-ingestable extensions and dotfiles", () => {
    const statuses = statusesFor([])
    const tree: FileNode[] = [
      { name: ".env", path: "/project/raw/sources/.env", is_dir: false },
      { name: "script.py", path: "/project/raw/sources/script.py", is_dir: false },
      { name: "doc.md", path: "/project/raw/sources/doc.md", is_dir: false },
    ]
    expect(collectIngestCandidates(tree, statuses).map((file) => file.name)).toEqual(["doc.md"])
  })

  it("does not mutate the input tree", () => {
    const before = JSON.stringify(BATCH_TREE)
    collectIngestCandidates(BATCH_TREE, statusesFor([]))
    expect(JSON.stringify(BATCH_TREE)).toBe(before)
  })

  it("skips removed sources when an isRemovedPath predicate is supplied (design §5.1)", () => {
    const removed = new Set(["/project/raw/sources/Papers/a.pdf"])
    const files = collectIngestCandidates(
      BATCH_TREE,
      statusesFor([]),
      (path) => removed.has(path),
    )
    expect(files.map((file) => file.name).sort()).toEqual([
      "b.md", "c.docx", "config.yaml", "notes.txt",
    ])
    // Without the predicate the same tree still contains the removed file.
    expect(collectIngestCandidates(BATCH_TREE, statusesFor([])).map((file) => file.name))
      .toContain("a.pdf")
  })
})

describe("countIngestCandidatesByFolder", () => {
  it("counts candidates per folder and omits empty folders", () => {
    const counts = countIngestCandidatesByFolder(BATCH_TREE, statusesFor([
      ["/project/raw/sources/Papers/a.pdf", "ingested"],
      ["/project/raw/sources/Papers/nested/c.docx", "failed"],
    ]))
    expect(counts.get("/project/raw/sources/Papers")).toBe(1) // b.md only
    expect(counts.get("/project/raw/sources/Papers/nested")).toBe(0)
    expect(counts.has("/project/raw/sources")).toBe(false) // top level is not a folder entry
  })

  it("excludes removed sources from folder counts", () => {
    const removed = new Set(["/project/raw/sources/Papers/b.md"])
    const counts = countIngestCandidatesByFolder(
      BATCH_TREE,
      statusesFor([]),
      (path) => removed.has(path),
    )
    expect(counts.get("/project/raw/sources/Papers")).toBe(2) // a.pdf + nested/c.docx
  })
})

describe("findNodeByPath", () => {
  it("resolves nested folders and files from the original tree", () => {
    const folder = findNodeByPath(BATCH_TREE, "/project/raw/sources/Papers/nested")
    expect(folder?.name).toBe("nested")
    expect(findNodeByPath(BATCH_TREE, "/project/raw/sources/notes.txt")?.name).toBe("notes.txt")
  })

  it("returns null for unknown paths", () => {
    expect(findNodeByPath(BATCH_TREE, "/project/raw/sources/missing.md")).toBeNull()
  })
})

/**
 * Button-layout contract from the design doc §4.1 (原始资料页按钮调整):
 * the destructive clear-all action moves to the header as the last button,
 * the footer keeps only the file statistics. The repo has no component-
 * render test setup, so — like i18n-parity.test.ts — these assertions run
 * against the FILE contents and fail before anyone notices in the UI.
 */
describe("sources-view button layout (design doc §4.1)", () => {
  const sourceText = readFileSync(
    join(dirname(fileURLToPath(import.meta.url)), "sources-view.tsx"),
    "utf8",
  )
  const footerMarker = "{/* Footer keeps only the file statistics"
  const footerStart = sourceText.indexOf(footerMarker)
  const header = footerStart > 0 ? sourceText.slice(0, footerStart) : sourceText
  const footer = footerStart > 0 ? sourceText.slice(footerStart) : ""

  it("renders exactly one clear-all button and one refresh button, both in the header", () => {
    expect(footerStart).toBeGreaterThan(0)
    expect(header.match(/onClick=\{\(\) => void handleClearAllData\(\)\}/g)).toHaveLength(1)
    expect(header.match(/onClick=\{handleRefreshSources\}/g)).toHaveLength(1)
    // The header icon refresh keeps its tooltip (only the footer text button went away).
    expect(header).toContain('aria-label={t("sources.refreshFolder")}')
  })

  it("keeps the footer free of refresh and clear-all affordances", () => {
    expect(footer).not.toContain("handleRefreshSources")
    expect(footer).not.toContain("handleClearAllData")
    expect(footer).not.toContain("sources.refreshFolder")
    expect(footer).not.toContain("sources.clearAllData")
  })

  it("keeps the file statistics line in the footer", () => {
    expect(footer).toContain("sources.sourceCount")
  })
})
