/**
 * Runtime bootstrap + API helpers.
 *
 * The headless service injects `window.__LLM_WIKI_BOOTSTRAP__` into
 * `index.html`; the browser build uses it to locate the API and the per-run
 * token. There is no desktop shell, so no runtime branching is needed.
 */

export interface WebUiBootstrap {
  /** API namespace, e.g. `/api/v1`. */
  apiBase: string
  /** Per-run token; also accepted as `?token=` for EventSource. */
  token: string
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
  return webBootstrap()?.token ?? null
}

export function authHeaders(): Record<string, string> {
  const token = apiToken()
  return token ? { "X-LLM-Wiki-Token": token } : {}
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
