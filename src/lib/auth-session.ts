/**
 * Session-token persistence for the password gate.
 *
 * One key in localStorage (`llm-wiki.session`) holds `{ token, exp }` where
 * `exp` is a Unix timestamp in seconds (same unit the server uses for the
 * signed payload's `exp`). Expired / malformed entries are dropped on read —
 * this is only a local cleanup; whether a session is really valid is always
 * decided by the server (`/api/v1/auth/status` / any API request).
 *
 * Kept separate from `auth.ts` so `transport/runtime.ts` can read the token
 * without importing the HTTP helper layer (no circular dependency).
 */

export const SESSION_STORAGE_KEY = "llm-wiki.session"

interface StoredSession {
  token: string
  exp: number
}

function getStorage(): Storage | null {
  try {
    if (typeof localStorage === "undefined") return null
    return localStorage
  } catch {
    return null
  }
}

export function setSessionToken(token: string, expiresAt: number): void {
  const storage = getStorage()
  if (!storage) return
  try {
    storage.setItem(
      SESSION_STORAGE_KEY,
      JSON.stringify({ token, exp: expiresAt } satisfies StoredSession),
    )
  } catch {
    // Quota / private-mode failures must not break the login flow.
  }
}

export function clearSessionToken(): void {
  const storage = getStorage()
  if (!storage) return
  try {
    storage.removeItem(SESSION_STORAGE_KEY)
  } catch {
    // ignore
  }
}

/**
 * Return the stored token when present and unexpired, otherwise `null`.
 * Passing `nowSeconds` keeps expiry tests deterministic.
 */
export function getSessionToken(nowSeconds: number = Date.now() / 1000): string | null {
  const storage = getStorage()
  if (!storage) return null
  let raw: string | null
  try {
    raw = storage.getItem(SESSION_STORAGE_KEY)
  } catch {
    return null
  }
  if (!raw) return null

  let parsed: Partial<StoredSession>
  try {
    const value: unknown = JSON.parse(raw)
    if (!value || typeof value !== "object") {
      clearSessionToken()
      return null
    }
    parsed = value as Partial<StoredSession>
  } catch {
    clearSessionToken()
    return null
  }

  if (typeof parsed.token !== "string" || parsed.token.length === 0) {
    clearSessionToken()
    return null
  }
  if (
    typeof parsed.exp !== "number" ||
    !Number.isFinite(parsed.exp) ||
    parsed.exp <= nowSeconds
  ) {
    clearSessionToken()
    return null
  }
  return parsed.token
}
