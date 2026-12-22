import { apiUrl, authHeaders } from "./transport/runtime"
import { makeIdempotencyKey, type IngestCommand } from "./ingest-worker/protocol"

export interface CommandReceipt {
  commandId: string
  idempotencyKey?: string
}

/** All browser writes go through the durable, project-scoped command inbox. */
export async function sendIngestCommand(
  projectId: string,
  command: IngestCommand,
  idempotencyKey = makeIdempotencyKey(command.type),
): Promise<CommandReceipt> {
  const body = JSON.stringify({ command, idempotencyKey })
  for (let attempt = 0; ; attempt++) {
    let response: Response
    try {
      response = await fetch(apiUrl(`/projects/${encodeURIComponent(projectId)}/ingest/commands`), {
        method: "POST",
        headers: { ...authHeaders(), "Content-Type": "application/json" },
        body,
        signal: AbortSignal.timeout(10_000),
      })
    } catch (error) {
      if (attempt === 0) continue
      throw error
    }
    if (!response.ok) throw new Error(`Ingest command failed (${response.status}): ${await response.text()}`)
    const result = await response.json() as CommandReceipt & { ok?: boolean; error?: string }
    if (result.ok === false || !result.commandId) throw new Error(result.error ?? "Missing ingest command receipt")
    return result
  }
}

export async function fetchIngestResource<T>(
  projectId: string,
  resource: "queue" | "status" | "traces",
): Promise<T> {
  const response = await fetch(apiUrl(`/projects/${encodeURIComponent(projectId)}/ingest/${resource}`), {
    headers: authHeaders(),
    cache: "no-store",
    signal: AbortSignal.timeout(5_000),
  })
  if (!response.ok) throw new Error(`Ingest ${resource} failed (${response.status})`)
  return await response.json() as T
}
