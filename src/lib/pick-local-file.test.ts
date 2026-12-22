import { afterEach, describe, expect, it, vi } from "vitest"
import { pickLocalFile } from "./pick-local-file"

// Minimal DOM stubs — the helper only needs createElement/appendChild,
// add/removeEventListener, click and remove. No jsdom dependency required.
type Handler = () => void

class FakeInput {
  type = ""
  accept = ""
  style: Record<string, string> = {}
  files: File[] = []
  removed = false
  private handlers = new Map<string, Handler[]>()

  addEventListener(name: string, fn: Handler) {
    this.handlers.set(name, [...(this.handlers.get(name) ?? []), fn])
  }
  removeEventListener(name: string, fn: Handler) {
    this.handlers.set(name, (this.handlers.get(name) ?? []).filter((h) => h !== fn))
  }
  dispatch(name: string) {
    for (const h of [...(this.handlers.get(name) ?? [])]) h()
  }
  click() {
    latestInput = this
  }
  remove() {
    this.removed = true
  }
}

let latestInput: FakeInput
let windowHandlers: Map<string, Handler[]>

function fireWindow(name: string) {
  for (const h of [...(windowHandlers.get(name) ?? [])]) h()
}

function installDom() {
  latestInput = undefined as unknown as FakeInput
  windowHandlers = new Map()
  vi.stubGlobal("document", {
    createElement: (tag: string) => {
      expect(tag).toBe("input")
      latestInput = new FakeInput()
      return latestInput
    },
    body: { appendChild: () => {} },
  })
  vi.stubGlobal("window", {
    addEventListener: (name: string, fn: Handler) => {
      windowHandlers.set(name, [...(windowHandlers.get(name) ?? []), fn])
    },
    removeEventListener: (name: string, fn: Handler) => {
      windowHandlers.set(name, (windowHandlers.get(name) ?? []).filter((h) => h !== fn))
    },
    setTimeout: (fn: () => void, ms: number) => setTimeout(fn, ms),
  })
}

afterEach(() => vi.unstubAllGlobals())

describe("pickLocalFile", () => {
  it("keeps the selection when focus fires before change (Chromium/Windows)", async () => {
    installDom()
    const promise = pickLocalFile(".zip")
    const file = new File(["zip"], "project.llmwiki.zip")
    // Native dialog closes: files are already populated when focus arrives.
    latestInput.files = [file]
    fireWindow("focus")
    // A late change event must not matter — the promise is already settled.
    latestInput.dispatch("change")
    await expect(promise).resolves.toBe(file)
    expect(latestInput.removed).toBe(true)
  })

  it("returns null when the dialog is cancelled (focus, no files)", async () => {
    installDom()
    const promise = pickLocalFile(".zip")
    fireWindow("focus")
    await expect(promise).resolves.toBeNull()
    expect(latestInput.removed).toBe(true)
  })

  it("returns the file from change when no focus event occurs", async () => {
    installDom()
    const promise = pickLocalFile(".zip")
    const file = new File(["zip"], "p.zip")
    latestInput.files = [file]
    latestInput.dispatch("change")
    await expect(promise).resolves.toBe(file)
    expect(latestInput.removed).toBe(true)
  })
})
