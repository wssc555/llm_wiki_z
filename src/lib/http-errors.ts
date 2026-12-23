/**
 * True only for an explicit HTTP 404 error raised by the transport.
 *
 * The worker transport raises `HTTP 404: …` messages; the browser transport
 * attaches `status` to its errors. A plain `false` (as opposed to an error)
 * never counts as "not found", so auth/network failures still propagate.
 */
export function isNotFound(err: unknown): boolean {
  if (!(err instanceof Error)) return false
  if (/^HTTP 404:/.test(err.message)) return true
  return (err as Error & { status?: number }).status === 404
}
