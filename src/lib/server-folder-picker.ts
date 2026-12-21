/**
 * Bridge between the plain-TS transport layer and the React fallback picker.
 *
 * The server-side native folder picker (`POST /dialog/directory`, tkinter)
 * does not exist on headless/cloud installs. When it fails, `openDialog`
 * falls back to a browser-side picker that navigates the server filesystem
 * via `GET /dialog/directories`. That picker is a React component, but the
 * transport layer is plain TS — so the component registers a handler here
 * and `openDialog` calls through this module.
 */

export interface FolderPickerRequest {
  /** Window title, usually the i18n'd label of the button that opened it. */
  title?: string
  /** Directory to list first; empty string → the server user's home. */
  initialDir?: string
}

export type FolderPickerHandler = (
  request: FolderPickerRequest,
) => Promise<string | null>

let handler: FolderPickerHandler | null = null

/** Register (or clear with `null`) the active picker UI. */
export function registerServerFolderPicker(fn: FolderPickerHandler | null): void {
  handler = fn
}

/**
 * Ask the registered picker UI to pick a folder.
 * Returns the picked path, `null` when the user cancelled, or `undefined`
 * when no picker UI is mounted (the caller should keep its legacy fallback).
 */
export async function requestServerFolderPicker(
  request: FolderPickerRequest,
): Promise<string | null | undefined> {
  if (!handler) return undefined
  return handler(request)
}
