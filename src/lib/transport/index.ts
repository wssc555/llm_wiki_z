/**
 * Transport facade.
 *
 * The app runs as a browser WebUI against the Python headless service. Every
 * host capability is implemented once in `./http` (REST/SSE + browser APIs)
 * and re-exported here so call sites stay stable.
 */

export {
  invoke,
  requestJson,
  listen,
  resetEventSource,
  convertFileSrc,
  openDialog as open,
  saveDialog as save,
  messageDialog as message,
  openUrl,
  openPath,
  loadStore as load,
  getCurrentWindow,
  enableAutostart,
  disableAutostart,
  isAutostartEnabled,
  exportProjectArchive,
  uploadProjectArchive,
  listServerDirectories,
} from "./http"

export type { UnlistenFn, Theme, StoreLike, ProjectExportResult } from "./http"
export type {
  ServerDirectoryEntry,
  ServerDirectoryListing,
} from "./http"
export { webBootstrap, WebUiUnsupportedError } from "./runtime"

/** Transport is always HTTP now; kept for diagnostics and call-site clarity. */
export const transportMode = "http" as const
