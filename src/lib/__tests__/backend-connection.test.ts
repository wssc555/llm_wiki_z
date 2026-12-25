import { afterEach, beforeEach, describe, expect, it, vi } from "vitest"

vi.mock("@/lib/auth", () => {
  class AuthRequestError extends Error {
    status: number
    constructor(message: string, status: number) {
      super(message)
      this.name = "AuthRequestError"
      this.status = status
    }
  }
  return { AuthRequestError, authStatus: vi.fn() }
})

import { AuthRequestError, authStatus } from "@/lib/auth"
import {
  BACKEND_PROBE_TIMEOUT_MS,
  getBackendConnectionSnapshot,
  probeBackendConnection,
  reportEventSourceError,
  reportEventSourceOpened,
  resetBackendConnectionState,
  startBackendConnectionMonitor,
} from "@/lib/backend-connection"

const authStatusMock = vi.mocked(authStatus)

function deferred<T>() {
  let resolve!: (value: T | PromiseLike<T>) => void
  let reject!: (reason?: unknown) => void
  const promise = new Promise<T>((done, fail) => { resolve = done; reject = fail })
  return { promise, resolve, reject }
}

beforeEach(() => {
  resetBackendConnectionState()
})

afterEach(() => {
  vi.useRealTimers()
})

describe("backend connection state machine", () => {
  it("a successful probe reports connected", async () => {
    authStatusMock.mockResolvedValue({ configured: true, authenticated: true, locked: false, retryAfter: 0 })
    await probeBackendConnection()
    expect(getBackendConnectionSnapshot().status).toBe("connected")
  })

  it("an HTTP-level failure still proves reachability, a transport failure does not", async () => {
    authStatusMock.mockRejectedValue(new AuthRequestError("HTTP 401", 401))
    await probeBackendConnection()
    expect(getBackendConnectionSnapshot().status).toBe("connected")

    authStatusMock.mockRejectedValue(new AuthRequestError("fetch failed", 0))
    await probeBackendConnection()
    expect(getBackendConnectionSnapshot().status).toBe("disconnected")
  })

  it("a hanging probe disconnects after the bounded timeout", async () => {
    vi.useFakeTimers()
    authStatusMock.mockImplementation(() => new Promise(() => {}))
    const pending = probeBackendConnection()
    await vi.advanceTimersByTimeAsync(BACKEND_PROBE_TIMEOUT_MS + 10)
    await pending
    expect(getBackendConnectionSnapshot().status).toBe("disconnected")
  })

  it("a late response from an invalidated probe cannot overwrite newer evidence", async () => {
    vi.useFakeTimers()
    const stale = deferred<void>()
    authStatusMock.mockImplementationOnce(() => stale.promise as Promise<never>)
    const staleProbe = probeBackendConnection()

    // A newer probe supersedes the hanging one, then times out.
    reportEventSourceError()
    await vi.advanceTimersByTimeAsync(BACKEND_PROBE_TIMEOUT_MS + 10)

    stale.resolve()
    await staleProbe
    await Promise.resolve()

    const snapshot = getBackendConnectionSnapshot()
    expect(snapshot.status).toBe("disconnected")
    expect(snapshot.streamStatus).toBe("error")
  })

  it("SSE open is immediate evidence of reachability", () => {
    reportEventSourceOpened()
    const snapshot = getBackendConnectionSnapshot()
    expect(snapshot.status).toBe("connected")
    expect(snapshot.streamStatus).toBe("open")
    expect(snapshot.lastSuccessAt).not.toBeNull()
  })

  it("the monitor stops probing after its last user unsubscribes", async () => {
    vi.useFakeTimers()
    authStatusMock.mockResolvedValue({ configured: true, authenticated: true, locked: false, retryAfter: 0 })
    const stopA = startBackendConnectionMonitor()
    const stopB = startBackendConnectionMonitor()
    await vi.advanceTimersByTimeAsync(20_000)
    const probesWhileRunning = authStatusMock.mock.calls.length
    expect(probesWhileRunning).toBeGreaterThanOrEqual(3)

    // One subscriber leaving must not stop the shared monitor.
    stopA()
    await vi.advanceTimersByTimeAsync(20_000)
    expect(authStatusMock.mock.calls.length).toBeGreaterThan(probesWhileRunning)

    // The last subscriber leaving stops the timer.
    stopB()
    const probesAfterLastStop = authStatusMock.mock.calls.length
    await vi.advanceTimersByTimeAsync(20_000)
    expect(authStatusMock.mock.calls.length).toBe(probesAfterLastStop)
  })
})
