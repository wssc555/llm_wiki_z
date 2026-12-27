/**
 * Stable order-independent key for a duplicate group. Shared by the queue
 * engine's dedup-merge conflict key and the maintenance facade/UI.
 */
export function groupKey(slugs: readonly string[]): string {
  return [...slugs].map((slug) => slug.toLowerCase()).sort().join(",")
}
