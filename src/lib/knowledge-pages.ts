import { inferWikiTypeFromPath, wikiTypeLabel } from "@/lib/wiki-page-types"
import { filterPagesBySource } from "@/lib/knowledge-source-filter"
import { parseSources } from "@/lib/sources-merge"

export interface WikiPageInfo {
  path: string
  title: string
  type: string
  tags: string[]
  origin?: string
  sources: string[]
}

const TYPE_ORDER: Record<string, number> = {
  overview: 0,
  entity: 1,
  concept: 2,
  source: 3,
  synthesis: 4,
  finding: 5,
  thesis: 6,
  methodology: 7,
  comparison: 8,
  query: 9,
}

export function knowledgeTypeOrder(type: string): number {
  return TYPE_ORDER[type] ?? 99
}

export function parseWikiPageInfo(path: string, fileName: string, content: string): WikiPageInfo {
  let type = "other"
  let title = fileName.replace(".md", "").replace(/-/g, " ")
  const tags: string[] = []
  let origin: string | undefined
  const fmMatch = content.match(/^---\n([\s\S]*?)\n---/)
  if (fmMatch) {
    const fm = fmMatch[1]
    const typeMatch = fm.match(/^type:\s*(.+)$/m)
    if (typeMatch) type = typeMatch[1].trim().toLowerCase()
    const titleMatch = fm.match(/^title:\s*["']?(.+?)["']?\s*$/m)
    if (titleMatch) title = titleMatch[1].trim()
    const tagsMatch = fm.match(/^tags:\s*\[(.+?)\]/m)
    if (tagsMatch) {
      tags.push(...tagsMatch[1].split(",").map((tag) => tag.trim().replace(/["']/g, "")))
    }
    const originMatch = fm.match(/^origin:\s*(.+)$/m)
    if (originMatch) origin = originMatch[1].trim()
  }
  if (title === fileName.replace(".md", "").replace(/-/g, " ")) {
    const headingMatch = content.match(/^#\s+(.+)$/m)
    if (headingMatch) title = headingMatch[1].trim()
  }
  if (type === "other") {
    type = inferWikiTypeFromPath(path, fileName) ?? "other"
  }
  return { path, title, type, tags, origin, sources: parseSources(content) }
}

/**
 * Filter the metadata rows by source first, then by a case-insensitive
 * title/path substring. The query is trimmed and lowercased once per call,
 * and an empty query matches every page remaining after the source filter.
 */
export function filterKnowledgePages(
  pages: readonly WikiPageInfo[],
  selectedSource: string | null,
  query: string,
): WikiPageInfo[] {
  const sourceFiltered = filterPagesBySource(pages, selectedSource)
  const needle = query.trim().toLowerCase()
  if (!needle) return sourceFiltered
  return sourceFiltered.filter((page) =>
    page.title.toLowerCase().includes(needle) || page.path.toLowerCase().includes(needle),
  )
}

/** Group pages by type and sort groups by the fixed sidebar order. */
export function groupKnowledgePages(pages: readonly WikiPageInfo[]): Array<[string, WikiPageInfo[]]> {
  const grouped = new Map<string, WikiPageInfo[]>()
  for (const page of pages) {
    const list = grouped.get(page.type)
    if (list) list.push(page)
    else grouped.set(page.type, [page])
  }
  return [...grouped.entries()].sort((a, b) => {
    const orderA = knowledgeTypeOrder(a[0])
    const orderB = knowledgeTypeOrder(b[0])
    if (orderA === orderB) return wikiTypeLabel(a[0]).localeCompare(wikiTypeLabel(b[0]))
    return orderA - orderB
  })
}
