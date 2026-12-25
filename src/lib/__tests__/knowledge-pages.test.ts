import { describe, expect, it } from "vitest"
import { filterKnowledgePages, groupKnowledgePages, parseWikiPageInfo } from "@/lib/knowledge-pages"
import type { WikiPageInfo } from "@/lib/knowledge-pages"

function page(partial: Partial<WikiPageInfo> & { path: string; title: string }): WikiPageInfo {
  return { type: "entity", tags: [], sources: [], ...partial }
}

describe("filterKnowledgePages", () => {
  const pages = [
    page({ path: "wiki/entity/transformer.md", title: "Transformer", sources: ["paper.pdf"] }),
    page({ path: "wiki/entity/注意力机制.md", title: "注意力机制", sources: ["paper.pdf"] }),
    page({ path: "wiki/concept/flash-attention.md", title: "Flash Attention", sources: ["notes.md"] }),
    page({ path: "wiki/source/paper.md", title: "Paper Overview", sources: [] }),
  ]

  it("matches titles case-insensitively and as substrings", () => {
    expect(filterKnowledgePages(pages, null, "FLASH").map((p) => p.title))
      .toEqual(["Flash Attention"])
    expect(filterKnowledgePages(pages, null, "attention").map((p) => p.title)).toEqual([
      "Flash Attention",
    ])
  })

  it("matches CJK titles by substring", () => {
    expect(filterKnowledgePages(pages, null, "注意力")).toHaveLength(1)
    expect(filterKnowledgePages(pages, null, "注意力机制")[0].title).toBe("注意力机制")
  })

  it("matches by path when the title does not contain the query", () => {
    expect(filterKnowledgePages(pages, null, "paper.md").map((p) => p.title)).toEqual([
      "Paper Overview",
    ])
  })

  it("trims whitespace and treats a blank query as match-all", () => {
    expect(filterKnowledgePages(pages, null, "  ")).toHaveLength(pages.length)
    expect(filterKnowledgePages(pages, null, " transformer ")).toHaveLength(1)
  })

  it("returns nothing when nothing matches", () => {
    expect(filterKnowledgePages(pages, null, "does-not-exist")).toEqual([])
  })

  it("applies the source filter before the query", () => {
    expect(filterKnowledgePages(pages, "paper.pdf", "注意力")).toHaveLength(1)
    expect(filterKnowledgePages(pages, "notes.md", "transformer")).toEqual([])
    expect(filterKnowledgePages(pages, "paper.pdf", "")).toHaveLength(2)
  })
})

describe("groupKnowledgePages", () => {
  it("groups by type in the fixed sidebar order and counts per group", () => {
    const grouped = groupKnowledgePages([
      page({ path: "a.md", title: "A", type: "source" }),
      page({ path: "b.md", title: "B", type: "overview" }),
      page({ path: "c.md", title: "C", type: "entity" }),
      page({ path: "d.md", title: "D", type: "overview" }),
    ])
    expect(grouped.map(([type, items]) => ({ type, count: items.length }))).toEqual([
      { type: "overview", count: 2 },
      { type: "entity", count: 1 },
      { type: "source", count: 1 },
    ])
  })
})

describe("parseWikiPageInfo", () => {
  it("prefers front-matter title/type over path inference", () => {
    const info = parseWikiPageInfo(
      "wiki/entity/thing.md",
      "thing.md",
      "---\ntype: concept\ntitle: \"The Thing\"\ntags: [a, b]\n---\n# Fallback",
    )
    expect(info.title).toBe("The Thing")
    expect(info.type).toBe("concept")
    expect(info.tags).toEqual(["a", "b"])
  })
})
