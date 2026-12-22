import type { WikiProject } from "@/types/wiki"
import type { ScheduledImportConfig, SourceWatchConfig } from "@/stores/wiki-store"
import { requestJson } from "@/lib/transport/http"
import type { ScheduledImportStatus } from "@/lib/ingest-worker/scheduled-import"

export {
  isProjectManagedScheduledImportPath,
  isScheduledImportDue,
  isScheduledImportInternalPath,
  resolveImportPath,
  scheduledImportDestinationForFile,
  shouldSkipScheduledImportConfigFile,
  shouldSkipScheduledImportFile,
} from "@/lib/ingest-worker/scheduled-import"

function endpoint(projectId: string, resource: "config" | "status"): string {
  return `/projects/${encodeURIComponent(projectId)}/scheduled-import/${resource}`
}

export async function loadScheduledImportConfig(projectId: string): Promise<ScheduledImportConfig | null> {
  const result = await requestJson<{ config: ScheduledImportConfig | null }>(endpoint(projectId, "config"))
  return result.config
}

export async function saveScheduledImportConfig(
  projectId: string,
  config: Partial<ScheduledImportConfig>,
): Promise<void> {
  await requestJson(endpoint(projectId, "config"), {
    method: "PUT",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(config),
  })
}

export async function getScheduledImportStatus(projectId: string): Promise<ScheduledImportStatus> {
  const result = await requestJson<{ status: ScheduledImportStatus }>(endpoint(projectId, "status"))
  return result.status
}

/** Request a scan on the next worker tick; the browser never traverses files. */
export async function scanAndImport(
  project: WikiProject,
  importPath: string,
  _options: { runId?: number; allowInactive?: boolean; sourceWatchConfig?: SourceWatchConfig } = {},
): Promise<void> {
  if (!importPath) return
  await saveScheduledImportConfig(project.id, { path: importPath, lastScan: null })
}

/** Server startup owns scheduling; opening a page must not rewrite config. */
export function startScheduledImport(_project: WikiProject, _config: ScheduledImportConfig): void {}

/** Project navigation no longer stops the server-owned scheduler. */
export function stopScheduledImport(): void {}
