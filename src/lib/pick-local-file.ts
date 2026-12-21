/**
 * Browser `<input type="file">` wrapped in a Promise.
 *
 * The WebUI has no OS file-open dialog for files (only folders, via the
 * server-side picker), so file selection always goes through the browser's
 * own picker UI. Resolves `null` when the user cancelled.
 */
export function pickLocalFile(accept: string): Promise<File | null> {
  return new Promise<File | null>((resolve) => {
    const input = document.createElement("input")
    input.type = "file"
    input.accept = accept
    input.onchange = () => {
      resolve(input.files?.[0] ?? null)
    }
    // Window without a change event = user cancelled.
    window.addEventListener("focus", () => resolve(null), { once: true })
    input.click()
  })
}
