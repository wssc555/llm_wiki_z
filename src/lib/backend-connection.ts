import { useSyncExternalStore } from "react"
import { AuthRequestError, authStatus } from "@/lib/auth"

export type BackendConnectionStatus = "checking" | "connected" | "disconnected"
export type BackendEventStreamStatus = "idle" | "connecting" | "open" | "error"

export interface BackendConnectionSnapshot {
  status: BackendConnectionStatus
  streamStatus: BackendEventStreamStatus
  /** Set on each transition into ``connected``; stable while it stays up. */
  lastSuccessAt: number | null
  lastError: string | null
}

export const BACKEND_PROBE_INTERVAL_MS = 10_000
/** While the SSE stream is open it already proves reachability, so stretch the probe. */
export const BACKEND_PROBE_INTERVAL_STREAM_OPEN_MS = 60_000
export const BACKEND_PROBE_TIMEOUT_MS = 4_000

let snapshot: BackendConnectionSnapshot = {
  status: "checking",
  streamStatus: "idle",
  lastSuccessAt: null,
  lastError: null,
}
const listeners = new Set<() => void>()
let monitorUsers = 0
let monitorTimer: ReturnType<typeof setInterval> | undefined
let probeSequence = 0
let inFlightProbe: Promise<void> | undefined
/** When the last reachability evidence was recorded (probe start or SSE open). */
let lastProbeAt = 0

function publish(patch: Partial<BackendConnectionSnapshot>): void {
  const next = { ...snapshot, ...patch }
  if (
    next.status === snapshot.status
    && next.streamStatus === snapshot.streamStatus
    && next.lastSuccessAt === snapshot.lastSuccessAt
    && next.lastError === snapshot.lastError
  ) return
  snapshot = next
  for (const listener of listeners) {
    try { listener() } catch (error) { console.warn("[backend-connection] listener failed", error) }
  }
}

export function getBackendConnectionSnapshot(): BackendConnectionSnapshot {
  return snapshot
}

export function subscribeBackendConnection(listener: () => void): () => void {
  listeners.add(listener)
  return () => { listeners.delete(listener) }
}

export function useBackendConnection(): BackendConnectionSnapshot {
  return useSyncExternalStore(
    subscribeBackendConnection,
    getBackendConnectionSnapshot,
    getBackendConnectionSnapshot,
  )
}

/** Run one bounded /auth/status probe; stale responses are ignored by sequence. */
export function probeBackendConnection(): Promise<void> {
  if (inFlightProbe) return inFlightProbe
  lastProbeAt = Date.now()
  const sequence = ++probeSequence
  const controller = new AbortController()
  let rejectTimeout!: (reason?: unknown) => void
  const timeoutFailure = new Promise<never>((_, reject) => { rejectTimeout = reject })
  const timeout = setTimeout(() => {
    controller.abort()
    rejectTimeout(new Error("Backend probe timed out"))
  }, BACKEND_PROBE_TIMEOUT_MS)
  const operation = (async () => {
    try {
      await Promise.race([authStatus({ signal: controller.signal }), timeoutFailure])
      if (sequence !== probeSequence) return
      const now = Date.now()
      publish({
        status: "connected",
        // Keep the transition time stable while the backend stays up so a
        // successful periodic probe does not re-render the sidebar.
        lastSuccessAt: snapshot.status === "connected" ? snapshot.lastSuccessAt : now,
        lastError: null,
      })
    } catch (error) {
      if (sequence !== probeSequence) return
      const now = Date.now()
      // A 4xx/5xx response still proves the backend is reachable; auth flow
      // owns login state. Only transport failures (status 0) are disconnected.
      if (error instanceof AuthRequestError && error.status > 0) {
        publish({
          status: "connected",
          lastSuccessAt: snapshot.status === "connected" ? snapshot.lastSuccessAt : now,
          lastError: null,
        })
        return
      }
      publish({
        status: "disconnected",
        lastError: error instanceof Error ? error.message : String(error),
      })
    } finally {
      clearTimeout(timeout)
    }
  })()
  const request = operation.finally(() => {
    if (inFlightProbe === request) inFlightProbe = undefined
  })
  inFlightProbe = request
  return request
}

/** SSE `onopen` is immediate evidence that the service is reachable. */
export function reportEventSourceConnecting(): void {
  publish({ streamStatus: "connecting" })
}

export function reportEventSourceOpened(): void {
  probeSequence += 1
  // The open stream is reachability evidence; let it defer the next probe.
  lastProbeAt = Date.now()
  // An older probe response is now stale and must not overwrite SSE evidence.
  inFlightProbe = undefined
  publish({
    status: "connected",
    streamStatus: "open",
    lastSuccessAt: snapshot.status === "connected" ? snapshot.lastSuccessAt : Date.now(),
    lastError: null,
  })
}

/** SSE `onerror` may precede a server restart; verify with a short probe. */
export function reportEventSourceError(): void {
  publish({ streamStatus: "error" })
  // Start a fresh probe; any hanging earlier request is invalidated by sequence.
  probeSequence += 1
  inFlightProbe = undefined
  void probeBackendConnection().catch(() => {})
}

/** resetEventSource() closes the stream; reachability must be re-probed. */
export function reportEventSourceReset(): void {
  publish({ streamStatus: "idle" })
  probeSequence += 1
  inFlightProbe = undefined
  void probeBackendConnection().catch(() => {})
}

function probeOnVisible(): void {
  if (typeof document === "undefined" || document.visibilityState !== "hidden") {
    void probeBackendConnection().catch(() => {})
  }
}

/** Application-level monitor; reference-counted so StrictMode remounts are safe. */
export function startBackendConnectionMonitor(): () => void {
  monitorUsers += 1
  if (monitorUsers === 1) {
    void probeBackendConnection().catch(() => {})
    monitorTimer = setInterval(() => {
      // A hidden tab has nothing watching the status; probeOnVisible catches up.
      if (typeof document !== "undefined" && document.hidden) return
      // With the SSE stream open, transport errors drive short-cycle probing;
      // idle just stretches the heartbeat.
      if (
        snapshot.streamStatus === "open" &&
        Date.now() - lastProbeAt < BACKEND_PROBE_INTERVAL_STREAM_OPEN_MS
      ) {
        return
      }
      void probeBackendConnection().catch(() => {})
    }, BACKEND_PROBE_INTERVAL_MS)
    if (typeof document !== "undefined") {
      document.addEventListener("visibilitychange", probeOnVisible)
    }
  }
  let stopped = false
  return () => {
    if (stopped) return
    stopped = true
    monitorUsers = Math.max(0, monitorUsers - 1)
    if (monitorUsers === 0) {
      // Invalidate probes started while the monitor was active.
      probeSequence += 1
      inFlightProbe = undefined
      if (monitorTimer) clearInterval(monitorTimer)
      monitorTimer = undefined
      if (typeof document !== "undefined") {
        document.removeEventListener("visibilitychange", probeOnVisible)
      }
    }
  }
}

/** Tests only: drop probe state and pending responses. */
export function resetBackendConnectionState(): void {
  probeSequence += 1
  inFlightProbe = undefined
  lastProbeAt = 0
  snapshot = {
    status: "checking",
    streamStatus: "idle",
    lastSuccessAt: null,
    lastError: null,
  }
  for (const listener of listeners) listener()
}
