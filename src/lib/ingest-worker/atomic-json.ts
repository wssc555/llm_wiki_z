/**
 * Atomic JSON file persistence with backup recovery and corrupt-file quarantine.
 *
 * Used by the background ingest worker for queue snapshots and command
 * checkpoints. A torn/absent file must never be silently interpreted as an
 * empty queue: the last known good backup is restored first, and otherwise the
 * corrupt file is quarantined so the failure is visible and recoverable.
 */
import { randomBytes } from "node:crypto"
import { copyFile, mkdir, open, readFile, readdir, rename, unlink } from "node:fs/promises"
import { basename, dirname, join } from "node:path"

export interface ReadJsonResult<T> {
  value: T | null
  /** True when main was corrupt/missing and a valid backup was restored. */
  recovered: boolean
  /** True when main was corrupt and quarantined. */
  quarantined: boolean
  /** Path of the quarantine copy, when quarantined. */
  quarantinePath?: string
  /** Human-readable error when main was corrupt and no valid backup existed. */
  error?: string
}

function backupPath(path: string): string {
  return `${path}.bak`
}

async function writeTempAndRename(path: string, content: string): Promise<void> {
  const tmp = `${path}.tmp-${process.pid}-${randomBytes(6).toString("hex")}`
  await mkdir(dirname(path), { recursive: true })
  let handle: Awaited<ReturnType<typeof open>> | undefined
  try {
    handle = await open(tmp, "w")
    await handle.writeFile(content, "utf8")
    await handle.sync()
  } finally {
    await handle?.close()
  }
  await rename(tmp, path)
}

/**
 * Write `value` atomically. The previous good file is retained as `<path>.bak`
 * before the rename so a torn write can always be rolled back.
 */
export async function writeJsonAtomic(path: string, value: unknown): Promise<void> {
  const content = `${JSON.stringify(value, null, 2)}\n`
  await writeTempAndRename(path, content)
  // Mirror the just-committed good snapshot so a later torn write can always
  // be rolled back, including after the very first write.
  try {
    await copyFile(path, backupPath(path))
  } catch (err) {
    const code = (err as NodeJS.ErrnoException).code
    if (code !== "ENOENT" && code !== "EACCES" && code !== "EPERM") throw err
  }
}

/**
 * Read a JSON file, recovering from `<path>.bak` if main is missing or corrupt.
 * When both are corrupt, main is renamed to `<path>.corrupt-<ts>` and the caller
 * is told to stop consuming that project rather than starting from an empty state.
 */
export async function readJsonSafe<T>(path: string): Promise<ReadJsonResult<T>> {
  let mainError: string | undefined
  try {
    const raw = await readFile(path, "utf8")
    return { value: JSON.parse(raw) as T, recovered: false, quarantined: false }
  } catch (err) {
    const code = (err as NodeJS.ErrnoException).code
    if (code !== "ENOENT") {
      mainError = err instanceof Error ? err.message : String(err)
    }
  }

  const bak = backupPath(path)
  try {
    const raw = await readFile(bak, "utf8")
    const value = JSON.parse(raw) as T
    if (mainError !== undefined) {
      // Restore the last known good snapshot before resuming.
      await writeTempAndRename(path, raw)
    }
    return { value, recovered: true, quarantined: false }
  } catch (error) {
    if ((error as NodeJS.ErrnoException).code !== "ENOENT") {
      mainError ??= `unusable backup: ${String(error)}`
    }
  }

  if (mainError === undefined) {
    const files = await readdir(dirname(path)).catch((error: NodeJS.ErrnoException) => {
      if (error.code === "ENOENT") return []
      throw error
    })
    const quarantined = files.find((name) => name.startsWith(`${basename(path)}.corrupt-`))
    if (quarantined) return {
      value: null, recovered: false, quarantined: true,
      quarantinePath: join(dirname(path), quarantined),
      error: "Queue snapshot remains quarantined; restore it before restarting this project",
    }
    return { value: null, recovered: false, quarantined: false }
  }

  const quarantinePath = `${path}.corrupt-${Date.now()}-${randomBytes(3).toString("hex")}`
  try {
    await rename(path, quarantinePath)
  } catch (err) {
    const code = (err as NodeJS.ErrnoException).code
    if (code !== "ENOENT") throw err
  }
  return {
    value: null,
    recovered: false,
    quarantined: true,
    quarantinePath,
    error: `corrupt JSON (${mainError}); quarantined at ${quarantinePath}`,
  }
}

/** Remove a temporary file left by a killed writer, ignoring absence. */
export async function removeQuietly(path: string): Promise<void> {
  try {
    await unlink(path)
  } catch (err) {
    const code = (err as NodeJS.ErrnoException).code
    if (code !== "ENOENT") throw err
  }
}
