import type { FileNode } from "@/types/wiki"
import { normalizePath } from "@/lib/path-utils"
import { isIngestableSourcePath } from "@/lib/source-lifecycle"

/**
 * Pure split of a raw-source selection into the parts of a batch extraction
 * (design doc §5.2):
 *
 * ```
 * S (selection) → C = S ∩ ingestable ∩ not removed ∩ still on disk
 *   P = C ∩ not ingested ∩ not queued   → plain ingest
 *   R = C ∩ ingested                    → overwrite (wipe derived data, re-ingest)
 * ```
 *
 * Nothing here touches the filesystem or React: the view maps files onto this
 * split and decides whether to show the overwrite confirmation.
 */
export type SourceIngestStatus =
  | "not-ingested"
  | "ingested"
  | "pending"
  | "processing"
  | "done"
  | "failed"
  | "cancelled"

export type SourceStatusMap = ReadonlyMap<string, SourceIngestStatus>

export interface BatchIngestPlan {
  /** `P` — queue for a first-time extraction. */
  toIngest: string[]
  /** `R` — already ingested; requires confirmation, then wipe + re-ingest. */
  toOverwrite: string[]
  /** Already pending/processing in the ingest queue — skipped. */
  queued: string[]
  /** Extension not supported for ingestion (and not a sensitive config file). */
  unsupported: string[]
  /** Present on the removed list — skipped until restored. */
  removed: string[]
  /** Selected earlier but gone from the current tree (external delete). */
  missing: string[]
}

export interface BatchIngestPlanInput {
  selectedPaths: readonly string[]
  statuses: SourceStatusMap
  /** File paths currently present in the (removal-filtered) tree. */
  treePaths?: ReadonlySet<string>
  /** Removal check; typically `isRemovedSourceSync(pp, path)`. */
  isRemoved?: (path: string) => boolean
  /** Override for tests/pipelines that allow a different extension set. */
  isIngestable?: (path: string) => boolean
}

export function emptyBatchIngestPlan(): BatchIngestPlan {
  return {
    toIngest: [],
    toOverwrite: [],
    queued: [],
    unsupported: [],
    removed: [],
    missing: [],
  }
}

export function planBatchIngest(input: BatchIngestPlanInput): BatchIngestPlan {
  const plan = emptyBatchIngestPlan()
  const isIngestable = input.isIngestable ?? isIngestableSourcePath
  const isRemoved = input.isRemoved ?? (() => false)
  const seen = new Set<string>()

  for (const path of input.selectedPaths) {
    if (seen.has(path)) continue
    seen.add(path)

    if (input.treePaths && !input.treePaths.has(path)) {
      plan.missing.push(path)
      continue
    }
    if (isRemoved(path)) {
      plan.removed.push(path)
      continue
    }
    if (!isIngestable(path)) {
      plan.unsupported.push(path)
      continue
    }
    const status = input.statuses.get(path) ?? "not-ingested"
    if (status === "pending" || status === "processing") {
      plan.queued.push(path)
      continue
    }
    if (status === "ingested") {
      plan.toOverwrite.push(path)
      continue
    }
    plan.toIngest.push(path)
  }

  return plan
}

/** Files the batch will actually queue (P ∪ R). */
export function batchIngestTargets(plan: BatchIngestPlan): string[] {
  return [...plan.toIngest, ...plan.toOverwrite]
}

/** Files the batch deliberately leaves alone. */
export function batchIngestSkippedCount(plan: BatchIngestPlan): number {
  return (
    plan.queued.length +
    plan.unsupported.length +
    plan.removed.length +
    plan.missing.length
  )
}

/** True when the extract button has nothing to do. */
export function isEmptyBatchIngestPlan(plan: BatchIngestPlan): boolean {
  return plan.toIngest.length === 0 && plan.toOverwrite.length === 0
}
/**
 * A file still needs its first successful extraction when it has never been
 * ingested, or a previous attempt failed / was cancelled — the same set
 * `planBatchIngest` routes to the plain-ingest bucket. In-flight
 * (pending/processing) and resolved (ingested/done) files are excluded.
 */
export function isUnparsedStatus(status: SourceIngestStatus | undefined): boolean {
  return (
    status !== "ingested" &&
    status !== "done" &&
    status !== "pending" &&
    status !== "processing"
  )
}

/** Every not-yet-parsed file path in a (removal-filtered) source tree. */
export function collectUnparsedFilePaths(
  nodes: readonly FileNode[],
  statuses: SourceStatusMap,
): string[] {
  const out: string[] = []
  const visit = (node: FileNode): void => {
    if (node.is_dir) {
      for (const child of node.children ?? []) visit(child)
      return
    }
    const key = normalizePath(node.path)
    if (isUnparsedStatus(statuses.get(key))) out.push(key)
  }
  for (const node of nodes) visit(node)
  return out
}
