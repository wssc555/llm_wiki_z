/**
 * Shared HTTP helpers.
 *
 * Every part of the app that hits a user-configured URL (LLM chat, embedding,
 * web search, …) imports from here rather than calling `fetch` directly, so
 * requests that would fail the browser CORS preflight are forwarded through
 * the headless service's `/api/v1/proxy` endpoint.
 *
 *  - MiniMax's /anthropic endpoint: CORS allow-headers omits x-api-key
 *  - Volcengine Ark /api/coding/v3: CORS omits Authorization entirely
 *  - Any enterprise / on-prem gateway that doesn't anticipate browser origins
 *
 * In unit tests (vitest / node), `window` is undefined; `getHttpFetch`
 * returns the platform's native fetch so helpers can be imported anywhere.
 */

import { isProxyActive, type ProxyConfig } from "@/lib/proxy-config"
import { apiBase, authHeaders } from "@/lib/transport/runtime"

let proxyFetchPromise: Promise<typeof globalThis.fetch> | null = null

/** True when running outside a browser (vitest, SSR, any Node tooling). */
const isNodeEnv = typeof window === "undefined"

type ProxyRequestInit = RequestInit & {
  danger?: {
    acceptInvalidCerts?: boolean
    acceptInvalidHostnames?: boolean
  }
}

export function withProxyTlsSettings(
  init: RequestInit | undefined,
  proxy: ProxyConfig,
): ProxyRequestInit | undefined {
  if (!isProxyActive(proxy) || proxy.acceptInvalidCerts !== true) return init
  const pluginInit = init as ProxyRequestInit | undefined
  return {
    ...pluginInit,
    danger: {
      ...pluginInit?.danger,
      acceptInvalidCerts: true,
    },
  }
}

/**
 * Returns a fetch function. In the browser, requests leave from the service
 * so third-party LLM endpoints never see a browser origin. Call once per
 * request:
 *
 *   const httpFetch = await getHttpFetch()
 *   const response = await httpFetch(url, opts)
 *
 * The promise is cached, so repeated calls don't rebuild the wrapper.
 */
export function getHttpFetch(): Promise<typeof globalThis.fetch> {
  if (!proxyFetchPromise) {
    if (isNodeEnv) {
      // Bind so `this === globalThis` — Node's fetch requires it.
      proxyFetchPromise = Promise.resolve(globalThis.fetch.bind(globalThis))
    } else {
      proxyFetchPromise = Promise.resolve(webUiProxyFetch())
    }
  }
  return proxyFetchPromise
}

/**
 * Forward a request through the service's `/api/v1/proxy` endpoint.
 *
 * The body is buffered (LLM payloads are request/response, not uploads), while
 * the response body stays streamable so token-by-token SSE keeps working.
 * Upstream status codes and `Content-Type` are passed through unchanged.
 */
function webUiProxyFetch(): typeof globalThis.fetch {
  const proxied = async (input: RequestInfo | URL, init?: RequestInit): Promise<Response> => {
    const request = new Request(input as RequestInfo, init)
    const url = new URL(request.url, window.location.href).toString()
    const headers: Record<string, string> = {}
    request.headers.forEach((value, key) => {
      headers[key] = value
    })
    const method = request.method.toUpperCase()
    const body = method === "GET" || method === "HEAD" ? undefined : await request.text()
    return fetch(`${apiBase()}/proxy`, {
      method: "POST",
      headers: { "Content-Type": "application/json", ...authHeaders() },
      body: JSON.stringify({ url, method, headers, body }),
    })
  }
  return proxied as typeof globalThis.fetch
}

/**
 * Detect fetch-level network failures across browser engines. Each platform
 * phrases the same failure class differently:
 *
 *   macOS / iOS (WebKit):       Error,  message === "Load failed"
 *   Windows    (Edge WebView2): TypeError, message === "Failed to fetch"
 *   Linux      (WebKitGTK):     Error,  message === "Load failed"
 *
 * They all collapse DNS / TLS / connection-refused / CORS-preflight
 * into a single opaque error with no structured detail.
 */
export function isFetchNetworkError(err: unknown): boolean {
  if (!(err instanceof Error)) return false
  if (err.name === "AbortError") return false
  if (err.name === "TypeError") return true
  if (err.message === "Load failed") return true
  if (err.message === "Failed to fetch") return true
  if (err.message.includes("network error")) return true
  return false
}
