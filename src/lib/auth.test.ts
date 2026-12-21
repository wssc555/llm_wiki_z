import { afterEach, beforeEach, describe, expect, it, vi } from "vitest"

import {
  AuthRequestError,
  MIN_PASSWORD_LENGTH,
  SESSION_STORAGE_KEY,
  authStatus,
  clearSessionToken,
  getSessionToken,
  login,
  setSessionToken,
  setupPassword,
} from "@/lib/auth"
import { requestJson } from "@/lib/transport/http"
import { apiToken, webBootstrap, type WebUiBootstrap } from "@/lib/transport/runtime"
import { notifyAuthRecheck, useAuthStore } from "@/stores/auth-store"

function createMemoryStorage(): Storage {
  const data = new Map<string, string>()
  return {
    get length() {
      return data.size
    },
    clear: () => data.clear(),
    getItem: (key: string) => data.get(key) ?? null,
    key: (index: number) => [...data.keys()][index] ?? null,
    removeItem: (key: string) => {
      data.delete(key)
    },
    setItem: (key: string, value: string) => {
      data.set(key, String(value))
    },
  }
}

/** Far enough in the future for production-code `Date.now()` expiry checks. */
const FUTURE = Math.floor(Date.now() / 1000) + 3600

function setBootstrap(value: Partial<WebUiBootstrap> | null): void {
  const host = globalThis as { __LLM_WIKI_BOOTSTRAP__?: WebUiBootstrap }
  if (value === null) {
    delete host.__LLM_WIKI_BOOTSTRAP__
  } else {
    host.__LLM_WIKI_BOOTSTRAP__ = {
      apiBase: "/api/v1",
      token: "",
      version: "test",
      ...value,
    }
  }
}

function jsonResponse(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { "Content-Type": "application/json" },
  })
}

beforeEach(() => {
  vi.stubGlobal("localStorage", createMemoryStorage())
  setBootstrap(null)
  useAuthStore.setState({ epoch: 0 })
})

afterEach(() => {
  vi.unstubAllGlobals()
  vi.restoreAllMocks()
  setBootstrap(null)
})

describe("session token storage", () => {
  it("round-trips token + expiry through localStorage", () => {
    setSessionToken("tok-1", 10_000)
    const raw = localStorage.getItem(SESSION_STORAGE_KEY)
    expect(raw).not.toBeNull()
    expect(JSON.parse(raw as string)).toEqual({ token: "tok-1", exp: 10_000 })
    expect(getSessionToken(9_999)).toBe("tok-1")
  })

  it("treats exp as exclusive and cleans up expired entries", () => {
    setSessionToken("tok-1", 1_000)
    expect(getSessionToken(1_000)).toBeNull()
    expect(localStorage.getItem(SESSION_STORAGE_KEY)).toBeNull()
    expect(getSessionToken(1_001)).toBeNull()
  })

  it("clears malformed entries and supports explicit clear", () => {
    localStorage.setItem(SESSION_STORAGE_KEY, "{broken")
    expect(getSessionToken()).toBeNull()
    expect(localStorage.getItem(SESSION_STORAGE_KEY)).toBeNull()

    localStorage.setItem(SESSION_STORAGE_KEY, JSON.stringify({ token: "", exp: 9_999 }))
    expect(getSessionToken()).toBeNull()

    setSessionToken("tok-2", 10_000)
    clearSessionToken()
    expect(localStorage.getItem(SESSION_STORAGE_KEY)).toBeNull()
  })
})

describe("apiToken token-source selection", () => {
  it("falls back to the stored session token when there is no bootstrap payload", () => {
    setSessionToken("session-tok", FUTURE)
    expect(webBootstrap()).toBeNull()
    expect(apiToken()).toBe("session-tok")
  })

  it("uses the session token when authRequired is set (even with empty bootstrap token)", () => {
    setBootstrap({ token: "", authRequired: true })
    setSessionToken("session-tok", FUTURE)
    expect(apiToken()).toBe("session-tok")
  })

  it("returns null when authRequired is set but no session token exists", () => {
    setBootstrap({ token: "should-be-ignored", authRequired: true })
    expect(apiToken()).toBeNull()
  })

  it("prefers an injected bootstrap token while no password is configured", () => {
    // Reset flow: a stale localStorage session must not shadow the freshly
    // injected web_token.
    setBootstrap({ token: "boot-token", authRequired: false })
    setSessionToken("stale-session", FUTURE)
    expect(apiToken()).toBe("boot-token")
  })

  it("falls back to the session token when bootstrap token is empty and auth not required", () => {
    setBootstrap({ token: "", authRequired: false })
    setSessionToken("session-tok", FUTURE)
    expect(apiToken()).toBe("session-tok")
  })
})

describe("auth API client", () => {
  it("authStatus parses the status payload and sends the session token", async () => {
    setBootstrap({ token: "", authRequired: true })
    setSessionToken("session-tok", FUTURE)
    const fetchMock = vi.fn().mockResolvedValue(
      jsonResponse({
        ok: true,
        configured: true,
        authenticated: true,
        locked: false,
        retryAfter: 0,
      }),
    )
    vi.stubGlobal("fetch", fetchMock)

    const status = await authStatus()
    expect(status).toEqual({
      configured: true,
      authenticated: true,
      locked: false,
      retryAfter: 0,
    })
    expect(fetchMock).toHaveBeenCalledTimes(1)
    const [url, init] = fetchMock.mock.calls[0] as [string, RequestInit]
    expect(url).toBe("/api/v1/auth/status")
    expect((init.headers as Record<string, string>)["X-LLM-Wiki-Token"]).toBe(
      "session-tok",
    )
  })

  it("setupPassword stores the issued token and switches the bootstrap source", async () => {
    setBootstrap({ token: "old-web-token", authRequired: false })
    vi.stubGlobal(
      "fetch",
      vi.fn().mockResolvedValue(jsonResponse({ ok: true, token: "new-session", expiresAt: FUTURE })),
    )

    const session = await setupPassword("secret1")
    expect(session).toEqual({ token: "new-session", expiresAt: FUTURE })
    expect(getSessionToken()).toBe("new-session")
    // Without flipping authRequired, apiToken() would keep returning the now
    // invalid bootstrap token and every follow-up request would 401.
    expect(webBootstrap()?.authRequired).toBe(true)
    expect(apiToken()).toBe("new-session")
  })

  it("login surfaces remaining attempts and retryAfter from error envelopes", async () => {
    setBootstrap({ token: "", authRequired: true })
    const fetchMock = vi
      .fn()
      .mockResolvedValueOnce(
        jsonResponse({ ok: false, error: "Incorrect password", remaining: 2 }, 401),
      )
      .mockResolvedValueOnce(
        jsonResponse({ ok: false, error: "Too many failed attempts", retryAfter: 60 }, 429),
      )
    vi.stubGlobal("fetch", fetchMock)

    await expect(login("wrong-pass")).rejects.toBeInstanceOf(AuthRequestError)
    await expect(login("wrong-pass")).rejects.toMatchObject({
      status: 429,
      retryAfter: 60,
    })
    expect(MIN_PASSWORD_LENGTH).toBe(6)
  })

  it("maps network failures to status 0", async () => {
    setBootstrap({ token: "", authRequired: true })
    vi.stubGlobal("fetch", vi.fn().mockRejectedValue(new TypeError("Failed to fetch")))
    await expect(authStatus()).rejects.toMatchObject({ status: 0 })
  })
})

describe("401 handling in the transport request layer", () => {
  it("clears the session token and bumps the auth epoch on 401", async () => {
    setBootstrap({ token: "", authRequired: true })
    setSessionToken("expiring-token", FUTURE)
    vi.stubGlobal(
      "fetch",
      vi.fn().mockResolvedValue(jsonResponse({ ok: false, error: "Unauthorized" }, 401)),
    )

    const before = useAuthStore.getState().epoch
    await expect(requestJson("/state")).rejects.toThrow("Unauthorized")
    expect(localStorage.getItem(SESSION_STORAGE_KEY)).toBeNull()
    expect(getSessionToken()).toBeNull()
    expect(useAuthStore.getState().epoch).toBe(before + 1)
  })

  it("does not invalidate the session for a 401 from an auth endpoint", async () => {
    setBootstrap({ token: "", authRequired: true })
    setSessionToken("keep-me", FUTURE)
    vi.stubGlobal(
      "fetch",
      vi.fn().mockResolvedValue(jsonResponse({ ok: false, error: "Incorrect password" }, 401)),
    )

    const before = useAuthStore.getState().epoch
    await expect(requestJson("/auth/login")).rejects.toThrow("Incorrect password")
    expect(getSessionToken()).toBe("keep-me")
    expect(useAuthStore.getState().epoch).toBe(before)
  })

  it("notifyAuthRecheck bumps the epoch without dropping a live session", () => {
    // SSE transient errors (server restart, network blip) must not clear a
    // still-valid 7-day token; the /auth/status verdict decides that.
    setSessionToken("still-valid", FUTURE)
    const before = useAuthStore.getState().epoch
    notifyAuthRecheck()
    expect(useAuthStore.getState().epoch).toBe(before + 1)
    expect(getSessionToken()).toBe("still-valid")
  })

  it("leaves the session untouched on non-401 errors", async () => {
    setBootstrap({ token: "", authRequired: true })
    setSessionToken("keep-me", FUTURE)
    vi.stubGlobal(
      "fetch",
      vi.fn().mockResolvedValue(jsonResponse({ ok: false, error: "Server error" }, 500)),
    )

    await expect(requestJson("/state")).rejects.toThrow("Server error")
    expect(getSessionToken()).toBe("keep-me")
  })

  it("AuthRequestError instanceof survives the class hierarchy", () => {
    const err = new AuthRequestError("boom", 400)
    expect(err).toBeInstanceOf(Error)
    expect(err).toBeInstanceOf(AuthRequestError)
    expect(err.status).toBe(400)
  })
})
