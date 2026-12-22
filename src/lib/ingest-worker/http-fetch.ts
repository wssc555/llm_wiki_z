import { authHeaders, apiBase } from "./client"

/** Preserve the service's outbound proxy/TLS handling in headless executions. */
export async function getHttpFetch(): Promise<typeof globalThis.fetch> {
  return async (input, init) => {
    const request = new Request(input, init)
    const method = request.method.toUpperCase()
    return fetch(`${apiBase()}/proxy`, {
      method: "POST", signal: request.signal,
      headers: { "Content-Type": "application/json", ...authHeaders() },
      body: JSON.stringify({
        url: request.url, method, headers: Object.fromEntries(request.headers),
        body: method === "GET" || method === "HEAD" ? undefined : await request.text(),
      }),
    })
  }
}

export function isFetchNetworkError(error: unknown): boolean {
  return error instanceof TypeError || (error instanceof Error && /network error|fetch failed/i.test(error.message))
}
