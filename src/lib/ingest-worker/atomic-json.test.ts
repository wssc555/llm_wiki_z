import { mkdtemp, readFile, rm, writeFile } from "node:fs/promises"
import { tmpdir } from "node:os"
import { join } from "node:path"
import { afterEach, beforeEach, describe, expect, it } from "vitest"
import { readJsonSafe, writeJsonAtomic } from "./atomic-json"

describe("atomic-json", () => {
  let dir: string
  beforeEach(async () => {
    dir = await mkdtemp(join(tmpdir(), "llm-wiki-atomic-"))
  })
  afterEach(async () => {
    await rm(dir, { recursive: true, force: true })
  })

  it("writes and reads back JSON with a backup", async () => {
    const path = join(dir, "queue.json")
    await writeJsonAtomic(path, { revision: 1, items: ["a"] })
    expect(await readJsonSafe(path)).toEqual({
      value: { revision: 1, items: ["a"] },
      recovered: false,
      quarantined: false,
    })
    expect(JSON.parse(await readFile(`${path}.bak`, "utf8"))).toEqual({
      revision: 1,
      items: ["a"],
    })
  })

  it("recovers from a corrupt main file using the backup", async () => {
    const path = join(dir, "queue.json")
    await writeJsonAtomic(path, { revision: 7, items: ["b"] })
    await writeFile(path, "{truncated")
    const result = await readJsonSafe<{ revision: number }>(path)
    expect(result.recovered).toBe(true)
    expect(result.quarantined).toBe(false)
    expect(result.value).toEqual({ revision: 7, items: ["b"] })
    expect(JSON.parse(await readFile(path, "utf8"))).toEqual({ revision: 7, items: ["b"] })
  })

  it("quarantines a corrupt file when no valid backup exists", async () => {
    const path = join(dir, "queue.json")
    await writeFile(path, "{truncated")
    const result = await readJsonSafe(path)
    expect(result.value).toBeNull()
    expect(result.recovered).toBe(false)
    expect(result.quarantined).toBe(true)
    expect(result.error).toContain("corrupt JSON")
    expect(result.quarantinePath).toBeTruthy()
    expect(await readFile(result.quarantinePath!, "utf8")).toBe("{truncated")
    const retried = await readJsonSafe(path)
    expect(retried.quarantined).toBe(true)
    expect(retried.error).toContain("remains quarantined")
  })

  it("does not interpret a corrupt lone backup as an empty queue", async () => {
    const path = join(dir, "queue.json")
    await writeFile(`${path}.bak`, "{truncated")
    const result = await readJsonSafe(path)
    expect(result.quarantined).toBe(true)
    expect(result.error).toContain("unusable backup")
  })

  it("returns null for a missing file without quarantine", async () => {
    const result = await readJsonSafe(join(dir, "missing.json"))
    expect(result).toEqual({ value: null, recovered: false, quarantined: false })
  })
})
