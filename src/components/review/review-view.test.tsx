// @vitest-environment happy-dom
import { act } from "react"
import { createRoot, type Root } from "react-dom/client"
import { afterEach, beforeEach, describe, expect, it } from "vitest"
import i18n from "@/i18n"
import { ReviewView } from "./review-view"

let container: HTMLDivElement
let root: Root

beforeEach(async () => {
  Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true })
  await i18n.changeLanguage("en")
  container = document.createElement("div")
  document.body.appendChild(container)
  root = createRoot(container)
})

afterEach(async () => {
  await act(async () => {
    root.unmount()
  })
  container.remove()
})

describe("ReviewView", () => {
  it("mounts with the empty review state", async () => {
    await act(async () => {
      root.render(<ReviewView />)
    })

    expect(container.textContent).toContain("Review")
    expect(container.textContent).toContain("All clear")
  })
})
