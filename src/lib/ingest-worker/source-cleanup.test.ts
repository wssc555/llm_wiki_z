import { beforeEach, describe, expect, it, vi } from "vitest"
import { cleanupSource } from "./source-cleanup"
import { listDirectory, readFile, writeFile, deleteFile } from "@/commands/fs"
import { cascadeDeleteWikiPagesWithRefs } from "@/lib/wiki-page-delete"
import { removeFromIngestCache } from "@/lib/ingest-cache"

vi.mock("@/commands/fs", () => ({ deleteFile: vi.fn(), listDirectory: vi.fn(), readFile: vi.fn(), writeFile: vi.fn() }))
vi.mock("@/lib/ingest-cache", () => ({ removeFromIngestCache: vi.fn() }))
vi.mock("@/lib/parsed-source-output", () => ({ removeParsedMarkdown: vi.fn() }))
vi.mock("@/lib/wiki-page-delete", () => ({ cascadeDeleteWikiPagesWithRefs: vi.fn(async (_root, paths) => ({ deletedPaths: paths })) }))

beforeEach(() => {
  vi.clearAllMocks()
  vi.mocked(readFile).mockResolvedValue("# Wiki Log\n")
  vi.mocked(listDirectory).mockResolvedValue([])
})

describe("worker source cleanup", () => {
  it("retains the source during reingest and clears its derived cache identities", async () => {
    await cleanupSource("/project", "/project/raw/sources/folder/a.txt", true)
    expect(deleteFile).not.toHaveBeenCalledWith("/project/raw/sources/folder/a.txt")
    expect(removeFromIngestCache).toHaveBeenCalledWith("/project", "folder/a.txt")
    expect(removeFromIngestCache).toHaveBeenCalledWith("/project", "a.txt")
  })

  it("deletes exclusively owned pages and rewrites shared source references", async () => {
    vi.mocked(listDirectory).mockResolvedValue([
      { name: "owned.md", path: "/project/wiki/owned.md", is_dir: false },
      { name: "shared.md", path: "/project/wiki/shared.md", is_dir: false },
      { name: "other.md", path: "/project/wiki/other.md", is_dir: false },
    ])
    vi.mocked(readFile).mockImplementation(async (path) => {
      if (path.endsWith("owned.md")) return "---\nsources: [folder/a.txt]\n---\nOwned"
      if (path.endsWith("shared.md")) return "---\nsources: [folder/a.txt, other.txt]\n---\nShared"
      if (path.endsWith("other.md")) return "---\nsources: [different/a.txt]\n---\nOther"
      return "# Wiki Log\n"
    })
    await cleanupSource("/project", "/project/raw/sources/folder/a.txt", false)
    expect(deleteFile).toHaveBeenCalledWith("/project/raw/sources/folder/a.txt")
    expect(cascadeDeleteWikiPagesWithRefs).toHaveBeenCalledWith("/project", ["/project/wiki/owned.md"])
    expect(writeFile).toHaveBeenCalledWith("/project/wiki/shared.md", expect.stringContaining("other.txt"))
    expect(vi.mocked(writeFile).mock.calls.some(([path]) => path.endsWith("other.md"))).toBe(false)
  })
})
