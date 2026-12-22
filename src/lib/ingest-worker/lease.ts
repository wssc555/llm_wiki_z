import { postJson, workerIdentity } from "./client"

interface SharedLease {
  users: number
  token: Promise<string>
  controller: AbortController
  timer?: ReturnType<typeof setInterval>
  renewing?: Promise<void>
  releasing?: Promise<void>
  failure?: unknown
}

const leases = new Map<string, SharedLease>()

/**
 * The project lease is busy because another writer (WebUI lint/chat stream,
 * page mutation, MCP write) currently holds it. Task runs treat this as a
 * transient condition: the queue retries shortly without consuming its
 * permanent-failure budget.
 */
export class LeaseBusyError extends Error {
  readonly transient = true
}

/** Normalize a lease-endpoint failure; 409 always means "lease is held elsewhere". */
export function toLeaseBusy(error: unknown): unknown {
  if (error instanceof LeaseBusyError) return error
  const message = error instanceof Error ? error.message : String(error)
  if (!/^HTTP 409/.test(message)) return error
  // Extract the server's plain message from the JSON envelope when possible.
  const match = message.match(/^HTTP 409:\s*(\{.*)$/s)
  if (match) {
    try {
      const body = JSON.parse(match[1]) as { error?: string }
      if (typeof body.error === "string" && body.error) return new LeaseBusyError(body.error)
    } catch { /* fall through to the raw message */ }
  }
  return new LeaseBusyError(message)
}

export function isLeaseBusy(error: unknown): boolean {
  return error instanceof LeaseBusyError
    || (error instanceof Error && (error as { transient?: boolean }).transient === true)
}

/** Concurrent tasks share one process-owned project lease, released after the last writer drains. */
export async function acquireProjectLease(projectId: string) {
  const endpoint = `/projects/${encodeURIComponent(projectId)}/ingest/lease`
  let shared = leases.get(projectId)
  if (shared?.releasing) {
    await shared.releasing
    return acquireProjectLease(projectId)
  }
  if (!shared) {
    const identity = workerIdentity()
    const body = { holder: `ingest-worker:${projectId}`, ttlS: 60, instanceId: identity.instanceId, generation: identity.generation }
    shared = {
      users: 0, controller: new AbortController(),
      token: postJson<{ token: string }>(endpoint, body)
        .then((result) => result.token)
        .catch((error) => { throw toLeaseBusy(error) }),
    }
    const lease = shared
    leases.set(projectId, lease)
    shared.timer = setInterval(() => {
      if (lease.renewing || lease.failure) return
      lease.renewing = lease.token.then(async (token) => {
        const renewed = await postJson<{ token: string }>(endpoint, body)
        if (renewed.token !== token) throw new Error("Project lease expired during ingest")
      }).catch((error) => { lease.failure = toLeaseBusy(error); lease.controller.abort() })
        .finally(() => { lease.renewing = undefined })
    }, 15_000)
  }
  const lease = shared
  lease.users += 1
  let token: string
  try { token = await lease.token }
  catch (error) {
    lease.users -= 1
    if (!lease.users) { clearInterval(lease.timer); leases.delete(projectId) }
    throw error
  }
  let released = false
  return {
    token,
    signal: lease.controller.signal,
    check() { if (lease.failure) throw lease.failure },
    /** Root-cause failure (if any) stored when the shared lease died mid-run. */
    get failure(): unknown { return lease.failure },
    async release(): Promise<void> {
      if (released) return
      released = true
      lease.users -= 1
      if (lease.users) return
      clearInterval(lease.timer)
      lease.releasing = (async () => {
        await lease.renewing
        try { await postJson(endpoint, { token }, "DELETE") }
        finally { if (leases.get(projectId) === lease) leases.delete(projectId) }
      })()
      await lease.releasing
    },
  }
}
