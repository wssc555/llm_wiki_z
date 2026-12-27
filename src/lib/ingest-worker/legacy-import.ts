import { readFile, rename, unlink } from "node:fs/promises"
import { join } from "node:path"
import { validateDedupMergePayload } from "@/lib/task-payloads"

export interface LegacyDedupImport {
  /** Migrated task records ready to merge into the v2 restore input. */
  tasks: Record<string, unknown>[]
  /** Rename the old file so the import runs at most once. */
  markMigrated: () => Promise<void>
}

function snapshotTasks(existing: unknown): unknown[] {
  if (Array.isArray(existing)) return existing
  if (
    typeof existing === "object"
    && existing !== null
    && "tasks" in existing
    && Array.isArray(existing.tasks)
  ) {
    return existing.tasks
  }
  return []
}

function hasDedupTasks(existing: unknown): boolean {
  return snapshotTasks(existing).some((task) =>
    typeof task === "object"
    && task !== null
    && "kind" in task
    && task.kind === "dedup-merge",
  )
}

function validLegacyPayload(group: unknown, canonicalSlug: unknown): boolean {
  try {
    validateDedupMergePayload({ group, canonicalSlug })
    return true
  } catch {
    return false
  }
}

/**
 * Read `.llm-wiki/dedup-queue.json` and convert non-done tasks into queue
 * tasks. Returns null when the legacy file is absent/unreadable or when the
 * snapshot already contains dedup-merge tasks. Read failures are
 * non-critical and never block project restore.
 */
export async function loadLegacyDedupQueue(
  projectPath: string,
  existingSnapshot: unknown,
  now: () => number = Date.now,
): Promise<LegacyDedupImport | null> {
  const file = join(projectPath, ".llm-wiki", "dedup-queue.json")
  let raw: string
  try {
    raw = await readFile(file, "utf8")
  } catch {
    return null
  }
  let parsed: unknown
  try {
    parsed = JSON.parse(raw)
  } catch {
    return null
  }
  if (!Array.isArray(parsed)) return null
  if (hasDedupTasks(existingSnapshot)) return null

  const tasks: Record<string, unknown>[] = []
  parsed.forEach((entry, index) => {
    if (typeof entry !== "object" || entry === null || Array.isArray(entry)) return
    if (!("status" in entry) || !("group" in entry) || !("canonicalSlug" in entry)) return
    if (entry.status === "done") return
    const status = entry.status === "processing" ? "pending"
      : entry.status === "pending" || entry.status === "failed" || entry.status === "cancelled"
        ? entry.status
        : "pending"
    if (!validLegacyPayload(entry.group, entry.canonicalSlug)) return
    tasks.push({
      id: "id" in entry && typeof entry.id === "string" && entry.id
        ? entry.id
        : `dedup-legacy-${now()}-${index}`,
      ...("projectId" in entry && typeof entry.projectId === "string" ? { projectId: entry.projectId } : {}),
      kind: "dedup-merge",
      payload: { group: entry.group, canonicalSlug: entry.canonicalSlug },
      status,
      addedAt: "addedAt" in entry && typeof entry.addedAt === "number" ? entry.addedAt : now(),
      error: "error" in entry && typeof entry.error === "string" ? entry.error : null,
      retryCount: "retryCount" in entry && typeof entry.retryCount === "number" ? entry.retryCount : 0,
      held: true,
    })
  })

  return {
    tasks,
    markMigrated: async () => {
      const migrated = `${file}.migrated`
      try {
        await rename(file, migrated)
      } catch {
        try {
          await unlink(migrated)
          await rename(file, migrated)
        } catch {
          // Best-effort marker; a failed rename only risks a re-import attempt.
        }
      }
    },
  }
}

/** Append migrated records to any legacy or v2 snapshot shape for core.restore(). */
export function mergeLegacySnapshot(existing: unknown, legacyTasks: readonly Record<string, unknown>[]): unknown {
  if (legacyTasks.length === 0) return existing
  if (existing == null) return { tasks: [...legacyTasks] }
  if (Array.isArray(existing)) return { tasks: [...existing, ...legacyTasks] }
  if (typeof existing === "object" && existing !== null && "tasks" in existing && Array.isArray(existing.tasks)) {
    return { ...existing, tasks: [...existing.tasks, ...legacyTasks] }
  }
  return existing
}
