import type { ReviewItem, ReviewOption } from "@/stores/review-store"
import { normalizeReviewTitle } from "@/lib/review-utils"

// Same content-derived identity as the browser review store, without loading Zustand.
export function reviewIdFor(item: Pick<ReviewItem, "type" | "title">): string {
  const key = `${item.type}::${normalizeReviewTitle(item.title)}`
  let hash = 0x811c9dc5
  for (let index = 0; index < key.length; index += 1) {
    hash ^= key.charCodeAt(index)
    hash = Math.imul(hash, 0x01000193)
  }
  return `review-${(hash >>> 0).toString(16).padStart(8, "0")}`
}

function union(a?: string[], b?: string[]): string[] | undefined {
  const values = [...new Set([...(a ?? []), ...(b ?? [])])]
  return values.length ? values : undefined
}

export function normalizeReviewItems(items: ReviewItem[]): ReviewItem[] {
  const byId = new Map<string, ReviewItem>()
  for (const raw of items) {
    const item = { ...raw, id: reviewIdFor(raw) }
    const existing = byId.get(item.id)
    if (!existing) { byId.set(item.id, item); continue }
    const options = new Map<string, ReviewOption>()
    for (const option of [...existing.options, ...item.options]) options.set(option.action, option)
    const resolved = existing.resolved || item.resolved
    byId.set(item.id, {
      ...existing, resolved,
      resolvedAction: resolved ? existing.resolvedAction ?? item.resolvedAction : undefined,
      description: existing.description || item.description,
      sourcePath: existing.sourcePath ?? item.sourcePath,
      affectedPages: union(existing.affectedPages, item.affectedPages),
      searchQueries: union(existing.searchQueries, item.searchQueries),
      options: [...options.values()], createdAt: Math.min(existing.createdAt, item.createdAt),
    })
  }
  return [...byId.values()]
}
