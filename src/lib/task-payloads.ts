/**
 * Payload/result wire shapes for non-ingest queue task kinds plus their
 * engine-side validation. Kept free of runtime store imports so both the
 * browser facades and the Node worker can share the types and validators.
 */
import type { DuplicateGroup } from "@/lib/dedup"
import type { ReviewRebuildCounts, ReviewRebuildFailure } from "@/lib/review-rebuild"
import type { ReviewItem } from "@/stores/review-store"

export interface IngestPayload {
  sourcePath: string
  folderContext: string
}

export type ReviewRebuildSnapshotItem = Pick<
  ReviewItem,
  "id" | "type" | "title" | "description" | "affectedPages"
>

export interface ReviewRebuildPayload {
  items: ReviewRebuildSnapshotItem[]
}

export interface ReviewRebuildProgressResult {
  phase: "rules" | "llm"
  done: number
  total: number
}

export interface ReviewRebuildTaskResult {
  phase: "rules" | "llm" | "done"
  done: number
  total: number
  counts?: ReviewRebuildCounts
  failures?: ReviewRebuildFailure[]
  llmSkipped?: boolean
  cancelled?: boolean
}

export interface DedupMergePayload {
  group: DuplicateGroup
  canonicalSlug: string
}

export interface DedupMergeResult {
  /** Canonical slug that absorbed the other group pages. */
  mergedInto: string
  /** Canonical page path plus every rewritten/removed page path. */
  pages: string[]
}

const REVIEW_TYPES: Record<string, true> = {
  contradiction: true,
  duplicate: true,
  "missing-page": true,
  confirm: true,
  suggestion: true,
}

export function validateReviewRebuildPayload(payload: unknown): asserts payload is ReviewRebuildPayload {
  if (typeof payload !== "object" || payload === null || Array.isArray(payload) || !("items" in payload)) {
    throw new Error("Invalid review rebuild payload")
  }
  const items = payload.items
  if (!Array.isArray(items) || items.length === 0) {
    throw new Error("Review rebuild payload requires a non-empty items list")
  }
  for (const item of items) {
    if (typeof item !== "object" || item === null || Array.isArray(item)) {
      throw new Error("Invalid review rebuild item in payload")
    }
    const valid = "id" in item && typeof item.id === "string" && item.id.length > 0
      && "type" in item && typeof item.type === "string" && REVIEW_TYPES[item.type] === true
      && "title" in item && typeof item.title === "string"
      && "description" in item && typeof item.description === "string"
    if (!valid) throw new Error("Invalid review rebuild item in payload")
    if (
      "affectedPages" in item && item.affectedPages !== undefined
      && (!Array.isArray(item.affectedPages)
        || !item.affectedPages.every((page: unknown) => typeof page === "string"))
    ) {
      throw new Error("Invalid review rebuild item in payload")
    }
  }
}

export function parseReviewRebuildPayload(payload: unknown): ReviewRebuildPayload {
  validateReviewRebuildPayload(payload)
  return payload
}

/** True when a rebuild task carries its terminal counts-bearing result. */
export function isReviewRebuildTaskResult(value: unknown): value is ReviewRebuildTaskResult {
  if (typeof value !== "object" || value === null || Array.isArray(value)) return false
  return "counts" in value && typeof value.counts === "object" && value.counts !== null
}

/** Materialize a snapshot item into the full ReviewItem shape the rebuild analyzer reads. */
export function reviewItemFromSnapshot(item: ReviewRebuildSnapshotItem): ReviewItem {
  return {
    ...item,
    options: [],
    resolved: false,
    createdAt: 0,
  }
}

export function validateDedupMergePayload(payload: unknown): asserts payload is DedupMergePayload {
  if (typeof payload !== "object" || payload === null || Array.isArray(payload) || !("group" in payload)) {
    throw new Error("Invalid dedup merge payload")
  }
  const group = payload.group
  if (typeof group !== "object" || group === null || Array.isArray(group) || !("slugs" in group)) {
    throw new Error("Dedup merge payload requires a group object")
  }
  const slugs = group.slugs
  if (
    !Array.isArray(slugs)
    || slugs.length === 0
    || !slugs.every((slug) => typeof slug === "string" && slug.length > 0)
  ) {
    throw new Error("Dedup merge payload requires a non-empty group.slugs list")
  }
  if (
    !("canonicalSlug" in payload)
    || typeof payload.canonicalSlug !== "string"
    || !payload.canonicalSlug
    || !slugs.includes(payload.canonicalSlug)
  ) {
    throw new Error("Dedup merge canonicalSlug must belong to group.slugs")
  }
}

export function parseDedupMergePayload(payload: unknown): DedupMergePayload {
  validateDedupMergePayload(payload)
  return payload
}
