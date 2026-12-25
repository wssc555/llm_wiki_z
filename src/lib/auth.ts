/**
 * Password gate client: status probe, setup/login/logout + session storage.
 *
 * These endpoints are deliberately called with plain `fetch` instead of the
 * shared transport `request()`: a 401 from `/auth/login` means "wrong
 * password" and must not trigger the global session-invalidation path.
 */

import {
  activateSessionAuth,
  apiBase,
  authHeaders,
} from "@/lib/transport/runtime"
import { clearSessionToken, setSessionToken } from "@/lib/auth-session"

export {
  SESSION_STORAGE_KEY,
  clearSessionToken,
  getSessionToken,
  setSessionToken,
} from "@/lib/auth-session"

/** Mirrors `auth.PASSWORD_MIN_LENGTH` on the server. */
export const MIN_PASSWORD_LENGTH = 6

export interface AuthStatus {
  configured: boolean
  authenticated: boolean
  locked: boolean
  retryAfter: number
}

export interface AuthSession {
  token: string
  expiresAt: number
}

/** Error carrying the HTTP status and the gate's extra fields. */
export class AuthRequestError extends Error {
  readonly status: number
  readonly retryAfter?: number
  readonly remaining?: number

  constructor(
    message: string,
    status: number,
    options?: { retryAfter?: number; remaining?: number },
  ) {
    super(message)
    this.name = "AuthRequestError"
    this.status = status
    this.retryAfter = options?.retryAfter
    this.remaining = options?.remaining
  }
}

async function authRequest<T>(path: string, init: RequestInit = {}): Promise<T> {
  const headers: Record<string, string> = {
    ...authHeaders(),
    ...((init.headers as Record<string, string> | undefined) ?? {}),
  }
  if (init.body !== undefined && !headers["Content-Type"]) {
    headers["Content-Type"] = "application/json"
  }

  let response: Response
  try {
    response = await fetch(`${apiBase()}${path}`, { ...init, headers })
  } catch (err) {
    // status 0 = transport failure (server down / network error).
    throw new AuthRequestError(err instanceof Error ? err.message : String(err), 0)
  }

  const text = await response.text().catch(() => "")
  let payload: Record<string, unknown> | null = null
  if (text) {
    try {
      const parsed: unknown = JSON.parse(text)
      if (parsed && typeof parsed === "object" && !Array.isArray(parsed)) {
        payload = parsed as Record<string, unknown>
      }
    } catch {
      // non-JSON error page — fall back to status text below
    }
  }

  if (!response.ok) {
    const message =
      typeof payload?.error === "string"
        ? payload.error
        : `${response.status} ${response.statusText}`.trim()
    throw new AuthRequestError(message, response.status, {
      retryAfter:
        typeof payload?.retryAfter === "number" ? payload.retryAfter : undefined,
      remaining:
        typeof payload?.remaining === "number" ? payload.remaining : undefined,
    })
  }
  return (payload ?? {}) as T
}

export async function authStatus(options: { signal?: AbortSignal } = {}): Promise<AuthStatus> {
  const body = await authRequest<{
    configured?: unknown
    authenticated?: unknown
    locked?: unknown
    retryAfter?: unknown
  }>("/auth/status", { signal: options.signal })
  return {
    configured: body.configured === true,
    authenticated: body.authenticated === true,
    locked: body.locked === true,
    retryAfter:
      typeof body.retryAfter === "number" && Number.isFinite(body.retryAfter)
        ? body.retryAfter
        : 0,
  }
}

async function startSession(
  path: "/auth/setup" | "/auth/login",
  password: string,
): Promise<AuthSession> {
  const body = await authRequest<{ token?: unknown; expiresAt?: unknown }>(path, {
    method: "POST",
    body: JSON.stringify({ password }),
  })
  if (typeof body.token !== "string" || typeof body.expiresAt !== "number") {
    throw new AuthRequestError("Invalid auth response", 0)
  }
  const session: AuthSession = { token: body.token, expiresAt: body.expiresAt }
  setSessionToken(session.token, session.expiresAt)
  // First-run setup may happen on a page whose bootstrap payload predates the
  // password (authRequired=false + now-stale web_token): switch token source
  // immediately without requiring a reload.
  activateSessionAuth()
  return session
}

export function setupPassword(password: string): Promise<AuthSession> {
  return startSession("/auth/setup", password)
}

export function login(password: string): Promise<AuthSession> {
  return startSession("/auth/login", password)
}

/** Clear the local session (server tokens are stateless; endpoint is a no-op). */
export async function logout(): Promise<void> {
  clearSessionToken()
  try {
    await fetch(`${apiBase()}/auth/logout`, {
      method: "POST",
      headers: authHeaders(),
    })
  } catch {
    // Best effort: the local copy is already gone.
  }
}
