import { readFileSync } from "node:fs"
import { describe, expect, it } from "vitest"
import { CHANGELOG } from "@/lib/changelog"

function readJson(path: URL): Record<string, unknown> {
  return JSON.parse(readFileSync(path, "utf8")) as Record<string, unknown>
}

describe("release metadata", () => {
  it("keeps the latest changelog version aligned with package.json", () => {
    const packageJson = readJson(new URL("../../package.json", import.meta.url))
    expect(CHANGELOG[0]?.version).toBe(packageJson.version)
  })
})
