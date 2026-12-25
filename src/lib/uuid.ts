/**
 * UUID v4 generation that also works outside secure contexts.
 *
 * `crypto.randomUUID` is only defined for potentially trustworthy origins
 * (HTTPS, localhost). When the app is served over plain HTTP from a LAN
 * address the property is undefined and a bare call throws
 * "crypto.randomUUID is not a function", which previously aborted batch
 * ingest enqueueing. Fall back to a v4 UUID built from getRandomValues, and
 * to Math.random only when WebCrypto is entirely absent.
 */
export function randomUUID(): string {
  const c = globalThis.crypto
  if (typeof c?.randomUUID === "function") return c.randomUUID()
  if (typeof c?.getRandomValues === "function") {
    const bytes = c.getRandomValues(new Uint8Array(16))
    bytes[6] = (bytes[6] & 0x0f) | 0x40
    bytes[8] = (bytes[8] & 0x3f) | 0x80
    const hex = Array.from(bytes, (b) => b.toString(16).padStart(2, "0")).join("")
    return `${hex.slice(0, 8)}-${hex.slice(8, 12)}-${hex.slice(12, 16)}-${hex.slice(16, 20)}-${hex.slice(20)}`
  }
  return "xxxxxxxx-xxxx-4xxx-yxxx-xxxxxxxxxxxx".replace(/[xy]/g, (ch) => {
    const r = (Math.random() * 16) | 0
    const v = ch === "x" ? r : (r & 0x3) | 0x8
    return v.toString(16)
  })
}
