import { deleteFile, listDirectory, readFile, writeFile } from "@/commands/fs"
import { getFileName, normalizePath } from "@/lib/path-utils"
import { sourceIdentityForPath, sourceReferenceIdentity } from "@/lib/source-identity"
import { parseSources, writeSources } from "@/lib/sources-merge"
import { removeFromIngestCache } from "@/lib/ingest-cache"
import { removeParsedMarkdown } from "@/lib/parsed-source-output"
import { cascadeDeleteWikiPagesWithRefs } from "@/lib/wiki-page-delete"
import type { FileNode } from "@/types/wiki"

function markdownFiles(nodes: FileNode[]): FileNode[] {
  return nodes.flatMap((node) => node.is_dir ? markdownFiles(node.children ?? []) : node.name.endsWith(".md") ? [node] : [])
}

async function deleteIfPresent(path: string): Promise<void> {
  try { await deleteFile(path) }
  catch (error) {
    if (!(error instanceof Error) || !/^HTTP 404:/.test(error.message)) throw error
  }
}

/** Headless source deletion using the same cache, source-reference and wiki cascade primitives. */
export async function cleanupSource(projectPath: string, sourcePath: string, fileAlreadyDeleted: boolean): Promise<void> {
  const root = normalizePath(projectPath)
  const source = normalizePath(sourcePath)
  const name = getFileName(source)
  const identity = sourceIdentityForPath(root, source)
  const reference = sourceReferenceIdentity(identity).toLowerCase()
  if (!fileAlreadyDeleted) await deleteIfPresent(source)
  await removeParsedMarkdown(root, source)
  await deleteIfPresent(`${root}/raw/sources/.cache/${name}.txt`)
  await deleteIfPresent(`${root}/raw/sources/.cache/${name}.txt.parser`)
  for (const key of new Set([identity, name])) await removeFromIngestCache(root, key)
  let nodes: FileNode[]
  try { nodes = await listDirectory(`${root}/wiki`) }
  catch (error) {
    if (error instanceof Error && /^HTTP 404:/.test(error.message)) return
    throw error
  }
  const pagesToDelete: string[] = []
  let rewritten = 0
  for (const file of markdownFiles(nodes)) {
    const content = await readFile(file.path)
    const sources = parseSources(content)
    const survivors = sources.filter((item) => {
      const normalized = normalizePath(item)
      if (sourceReferenceIdentity(normalized).toLowerCase() === reference) return false
      return normalized.includes("/") || normalized.toLowerCase() !== name.toLowerCase()
    })
    if (sources.length === survivors.length) continue
    if (!survivors.length) pagesToDelete.push(file.path)
    else { await writeFile(file.path, writeSources(content, survivors)); rewritten += 1 }
  }
  const deleted = pagesToDelete.length ? await cascadeDeleteWikiPagesWithRefs(root, pagesToDelete) : { deletedPaths: [] }
  const log = await readFile(`${root}/wiki/log.md`).catch(() => "# Wiki Log\n")
  await writeFile(`${root}/wiki/log.md`, `${log.trimEnd()}\n\n## [${new Date().toISOString().slice(0, 10)}] ${fileAlreadyDeleted ? "rerun/external delete" : "delete"} | ${identity}\n\nDeleted ${deleted.deletedPaths.length} wiki pages. ${rewritten} shared pages kept.\n`)
}
