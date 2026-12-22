import { pipelineContext } from "./context"

export class WorkerSessionExpired extends Error {}

export interface WorkerIdentity {
  serverUrl: string
  token: string
  instanceId: string
  serverInstanceId: string
  generation: number
}

let identity: WorkerIdentity | undefined

export function configureWorkerClient(value: WorkerIdentity): void {
  if (!/^https?:\/\//.test(value.serverUrl) || !value.token || !value.instanceId
    || !value.serverInstanceId || !Number.isInteger(value.generation) || value.generation < 1) {
    throw new Error("Missing or invalid worker session environment")
  }
  identity = { ...value, serverUrl: value.serverUrl.replace(/\/$/, "") }
}

export function workerIdentity(): WorkerIdentity {
  if (!identity) throw new Error("Worker client has not been configured")
  return identity
}

export function apiBase(): string { return `${workerIdentity().serverUrl}/api/v1` }

export function authHeaders(): Record<string, string> {
  const session = workerIdentity()
  const lease = pipelineContext.getStore()?.leaseToken
  return {
    "X-LLM-Wiki-Worker-Token": session.token,
    "X-LLM-Wiki-Worker-Instance": session.instanceId,
    "X-LLM-Wiki-Worker-Generation": String(session.generation),
    ...(lease ? { "X-LLM-Wiki-Lease": lease } : {}),
  }
}

export function apiPath(path: string, params?: Record<string, string | number | boolean | undefined>): string {
  const query = new URLSearchParams()
  for (const [key, value] of Object.entries(params ?? {})) {
    if (value !== undefined) query.set(key, String(value))
  }
  return `${path}${query.size ? `?${query}` : ""}`
}

export function apiUrl(path: string, params?: Record<string, string | number | boolean | undefined>): string {
  return `${apiBase()}${apiPath(path, params)}`
}

export async function waitForServerHealth(timeoutMs = 15_000): Promise<void> {
  const session = workerIdentity()
  const deadline = Date.now() + timeoutMs
  let lastError: unknown
  while (Date.now() < deadline) {
    try {
      const response = await fetch(`${session.serverUrl}/health`, {
        headers: authHeaders(),
        cache: "no-store",
        signal: AbortSignal.timeout(2_000),
      })
      if (response.ok) return
      lastError = new Error(`HTTP ${response.status}`)
    } catch (error) {
      lastError = error
    }
    await new Promise((resolve) => setTimeout(resolve, 100))
  }
  throw new Error(`Ingest worker could not reach server health endpoint: ${String(lastError)}`)
}

export async function request(path: string, init: RequestInit = {}): Promise<Response> {
  const context = pipelineContext.getStore()
  const response = await fetch(`${apiBase()}${path}`, {
    ...init,
    // Server-side filesystem mutations may outlive a disconnected HTTP request.
    // A task must await their responses before its cancellation receipt can drain.
    signal: init.signal ?? (context ? undefined : AbortSignal.timeout(60_000)),
    headers: { ...authHeaders(), ...Object.fromEntries(new Headers(init.headers)) },
  })
  if (response.status === 401 || response.status === 403) {
    throw new WorkerSessionExpired(`Worker session rejected (${response.status})`)
  }
  if (!response.ok) throw new Error(`HTTP ${response.status}: ${await response.text()}`)
  return response
}

export async function requestJson<T>(path: string, init: RequestInit = {}): Promise<T> {
  return await (await request(path, init)).json() as T
}

export function postJson<T>(path: string, body: unknown, method = "POST"): Promise<T> {
  return requestJson(path, { method, headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) })
}

export class WebUiUnsupportedError extends Error {
  constructor(command: string) { super(`Unsupported headless worker command: ${command}`) }
}
