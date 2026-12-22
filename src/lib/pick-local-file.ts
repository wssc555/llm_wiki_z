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
    // Keep the element in the DOM: detached inputs are unreliable in some
    // browsers. Hide it without `display:none` (Safari ignores clicks on it).
    input.style.position = "fixed"
    input.style.top = "0"
    input.style.left = "0"
    input.style.width = "1px"
    input.style.height = "1px"
    input.style.opacity = "0"
    input.style.pointerEvents = "none"
    document.body.appendChild(input)

    let settled = false

    function cleanup() {
      input.removeEventListener("change", onChange)
      input.removeEventListener("cancel", onCancel)
      window.removeEventListener("focus", onFocus)
      input.remove()
    }

    function finish(file: File | null) {
      if (settled) return
      settled = true
      cleanup()
      resolve(file)
    }

    function onChange() {
      finish(input.files?.[0] ?? null)
    }

    function onCancel() {
      finish(null)
    }

    // Closing the native dialog restores window focus BEFORE `change` fires
    // on Chromium/Windows. Resolving `null` here would swallow a valid
    // selection — the "choosing a zip does nothing" bug.
    function onFocus() {
      if (input.files && input.files.length > 0) {
        finish(input.files[0])
        return
      }
      // Nothing selected yet: give `change` a short grace period before
      // treating the focus event as a cancellation.
      window.setTimeout(() => {
        if (settled) return
        if (input.files && input.files.length > 0) finish(input.files[0])
        else finish(null)
      }, 300)
    }

    input.addEventListener("change", onChange)
    input.addEventListener("cancel", onCancel)
    window.addEventListener("focus", onFocus)
    input.click()
  })
}
