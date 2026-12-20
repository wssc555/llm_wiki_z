/**
 * Shared helpers for reasoning about review items.
 * Kept dependency-free so both the Zustand store and sweep logic can import
 * it without creating cycles or pulling heavy LLM modules into the store.
 */

// Common prefixes LLM may prepend in English or Chinese review titles.
// Kept in one place so dedupe and sweep agree on what "the same concept" means.
const REVIEW_TITLE_PREFIX_RE =
  /^(missing[\s-]?page[:：]\s*|duplicate[\s-]?page[:：]\s*|possible[\s-]?duplicate[:：]\s*|缺失页面[:：]\s*|缺少页面[:：]\s*|重复页面[:：]\s*|疑似重复[:：]\s*)/i

/**
 * Normalize a review title for equality comparison:
 *   - strip leading "Missing page:" / "缺失页面:" / etc.
 *   - collapse whitespace
 *   - lowercase
 *
 * Two review items with the same (type, normalized title) are considered
 * the same concept and should be merged rather than duplicated.
 */
export function normalizeReviewTitle(title: string): string {
  return title
    .trimStart()
    .replace(REVIEW_TITLE_PREFIX_RE, "")
    .replace(/\s+/g, " ")
    .trim()
    .toLowerCase()
}

/**
 * Normalize a page name for existence comparison. NFKC folds full-width and
 * compatibility forms so CJK / full-width variants compare equal.
 */
export function normalizeForExistence(value: string): string {
  return normalizeReviewTitle(value).normalize("NFKC").trim().toLowerCase()
}

/**
 * Decide whether an LLM `missing-page` finding actually refers to a page that
 * already exists. The LLM does not reliably cross-reference the file list, so
 * it flags entities whose page is already present. Only exact normalized names
 * are accepted here. Substring matching is unsafe because short, valid page
 * titles can also be ordinary words inside an unrelated missing-page finding.
 */
export function missingPageAlreadyExists(
  llmTitle: string,
  existingPageNames: Set<string>,
): boolean {
  const normalized = normalizeForExistence(llmTitle)
  if (!normalized) return false
  return existingPageNames.has(normalized)
}
