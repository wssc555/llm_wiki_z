/**
 * Documented defaults for the two global extraction concurrency knobs.
 *
 * They live in their own module (rather than inline in `project-store.ts`)
 * because three layers need them without importing each other:
 * `project-store.ts` (normalization), `wiki-store.ts` (initial state) and the
 * settings UI. Keep them in sync with `sourceWatchDefaults`' old values —
 * parsing 2 / ingest 1 — so an upgrade does not silently change throughput.
 */
export const DEFAULT_PARSING_CONCURRENCY = 2
export const DEFAULT_INGEST_CONCURRENCY = 1
export const DEFAULT_REVIEW_REBUILD_CONCURRENCY = 3
