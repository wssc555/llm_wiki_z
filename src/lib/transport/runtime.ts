/**
 * Runtime bootstrap + API helpers.
 *
 * The headless service injects `window.__LLM_WIKI_BOOTSTRAP__` into
 * `index.html`; the browser build uses it to locate the API and the per-run
 * token. There is no desktop shell, so no runtime branching is needed.
 */

import { getSessionToken } from "../auth-session"

export interface WebUiBootstrap {
  /** API namespace, e.g. `/api/v1`. */
  apiBase: string
  /** Per-run token; also accepted as `?token=` for EventSource. Empty when
   *  the login gate is active (the page then uses the localStorage session). */
  token: string
  /** True once a password is configured: credentials come from the signed
   *  session token in localStorage, never from the bootstrap payload. */
  authRequired?: boolean
  version: string
  headless?: boolean
}

type BootstrapHost = typeof globalThis & {
  __LLM_WIKI_BOOTSTRAP__?: WebUiBootstrap
}

export function webBootstrap(): WebUiBootstrap | null {
  const host = globalThis as BootstrapHost
  return host.__LLM_WIKI_BOOTSTRAP__ ?? null
}

export function apiBase(): string {
  return webBootstrap()?.apiBase ?? "/api/v1"
}

export function apiToken(): string | null {
  const bootstrap = webBootstrap()
  // Not "localStorage first": after deleting auth.json the server starts
  // injecting a fresh bootstrap token while a stale session token may still
  // sit in localStorage — the injected token must win in that state.
  if (bootstrap && !bootstrap.authRequired && bootstrap.token) {
    return bootstrap.token
  }
  // Login gate active (or LAN page without any bootstrap payload): only the
  // signed session token is accepted by the server.
  return getSessionToken()
}

/**
 * After a first-run setup succeeds in the same page load, the bootstrap
 * payload was rendered while no password existed (`authRequired: false` with
 * a now-invalid web_token). Flip the live object so `apiToken()` switches to
 * the freshly stored session token until the next reload.
 */
export function activateSessionAuth(): void {
  const bootstrap = webBootstrap()
  if (!bootstrap) return
  bootstrap.authRequired = true
  bootstrap.token = ""
}

export function authHeaders(): Record<string, string> {
  const token = apiToken()
  return token ? { "X-LLM-Wiki-Token": token } : {}
}

/** Clip bridge origin: same host as the WebUI, fixed port 19827. */
export function clipBase(): string {
  const hostname =
    typeof window === "undefined" || !window.location.hostname
      ? "127.0.0.1"
      : window.location.hostname
  return `http://${hostname}:19827`
}

/**
 * Build an API path + query WITHOUT the base, for callers that go through
 * `request()`/`postJson()` (those prepend `apiBase()` themselves — passing an
 * `apiUrl()` result here would double the `/api/v1` prefix).
 */
export function apiPath(path: string, params?: Record<string, string | number | boolean | undefined>): string {
  const search = new URLSearchParams()
  for (const [key, value] of Object.entries(params ?? {})) {
    if (value === undefined) continue
    search.set(key, String(value))
  }
  const token = apiToken()
  if (token) search.set("token", token)
  const query = search.toString()
  return `${path}${query ? `?${query}` : ""}`
}

/** Full URL — for direct fetches / asset `src` attributes that bypass `request()`. */
export function apiUrl(path: string, params?: Record<string, string | number | boolean | undefined>): string {
  return `${apiBase()}${apiPath(path, params)}`
}

export class WebUiUnsupportedError extends Error {
  readonly command: string

  constructor(command: string, detail?: string) {
    super(detail ?? `"${command}" is not available in the browser build.`)
    this.name = "WebUiUnsupportedError"
    this.command = command
  }
}
