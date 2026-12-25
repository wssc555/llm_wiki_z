/**
 * Shared parsed source cache for the knowledge graph and the retrieval graph.
 *
 * Both graphs need the same per-page title/type/sources/link data. Reading the
 * wiki twice was the cold-build bottleneck, so entries are parsed once, kept in
 * `.llm-wiki/graph-cache.json` alongside fingerprints, and incrementally
 * refreshed when the server's metadata endpoint reports changed files.
 */
import * as fsCommands from "@/commands/fs"
import { parseFrontmatter } from "@/lib/frontmatter"
import { normalizePath } from "@/lib/path-utils"
import type { FileNode } from "@/types/wiki"
import type { CommunityInfo, GraphEdge, GraphNode } from "./wiki-graph"

export const GRAPH_CACHE_VERSION = 1
export const GRAPH_PARSER_VERSION = 1
export const GRAPH_CACHE_RELATIVE_PATH = ".llm-wiki/graph-cache.json"
const GRAPH_FILE_READ_CONCURRENCY = 16
const MAX_LAYOUTS_PER_PROJECT = 12

const WIKILINK_REGEX = /\[\[([^\]|]+?)(?:\|[^\]]+?)?\]\]/g

export interface CachedGraphSource {
  /** Project-relative path (slash-separated), e.g. `wiki/concepts/a.md`. */
  relPath: string
  fileName: string
  id: string
  title: string
  type: string
  sources: string[]
  rawLinks: string[]
  size: number
  mtimeNs: number
}

export interface GraphSourceEntry extends CachedGraphSource {
  /** Absolute path in the currently opened project. */
  path: string
}

export interface GraphLayoutRecord {
  positions: Record<string, { x: number; y: number }>
  savedAt: number
}

export interface CachedGraphStructure {
  sourceHash: string
  nodes: GraphNode[]
  edges: GraphEdge[]
  communities: CommunityInfo[]
  savedAt: number
}

export interface GraphCacheData {
  version: number
  parserVersion: number
  projectId: string
  projectPath: string
  entries: CachedGraphSource[]
  structure?: CachedGraphStructure
  layouts: Record<string, GraphLayoutRecord>
}

export interface GraphSourceLoadResult {
  entries: GraphSourceEntry[]
  sourceHash: string
  metadataAvailable: boolean
  cache: GraphCacheData | null
}

interface CacheState {
  data: GraphCacheData | null
  loading: Promise<GraphCacheData | null> | null
  loaded: boolean
}

const cacheStore = new Map<string, CacheState>()
const writeChains = new Map<string, Promise<void>>()

function rootKey(projectPath: string): string {
  return normalizePath(projectPath)
}

function cachePathFor(projectPath: string): string {
  return `${rootKey(projectPath)}/${GRAPH_CACHE_RELATIVE_PATH}`
}

function fsCacheAvailable(): boolean {
  return typeof fsCommands.writeFileAtomic === "function"
    && typeof fsCommands.readFile === "function"
}

function isRecord(value: unknown): value is Record<string, unknown> {
  return Boolean(value) && typeof value === "object" && !Array.isArray(value)
}

function normalizeCache(raw: unknown, projectId?: string): GraphCacheData | null {
  if (!isRecord(raw)) return null
  if (raw.version !== GRAPH_CACHE_VERSION || raw.parserVersion !== GRAPH_PARSER_VERSION) return null
  if (typeof raw.projectId !== "string" || !raw.projectId) return null
  if (projectId && raw.projectId !== projectId) return null
  if (!Array.isArray(raw.entries)) return null
  const entries: CachedGraphSource[] = []
  for (const item of raw.entries) {
    if (!isRecord(item)) return null
    if (
      typeof item.relPath !== "string"
      || typeof item.fileName !== "string"
      || typeof item.id !== "string"
      || typeof item.title !== "string"
      || typeof item.type !== "string"
      || !Array.isArray(item.sources)
      || !item.sources.every((value) => typeof value === "string")
      || !Array.isArray(item.rawLinks)
      || !item.rawLinks.every((value) => typeof value === "string")
      || typeof item.size !== "number"
      || typeof item.mtimeNs !== "number"
    ) return null
    entries.push({
      relPath: item.relPath,
      fileName: item.fileName,
      id: item.id,
      title: item.title,
      type: item.type,
      sources: item.sources as string[],
      rawLinks: item.rawLinks as string[],
      size: item.size,
      mtimeNs: item.mtimeNs,
    })
  }
  const layouts: Record<string, GraphLayoutRecord> = {}
  if (isRecord(raw.layouts)) {
    for (const [key, value] of Object.entries(raw.layouts)) {
      if (!isRecord(value) || !isRecord(value.positions)) continue
      const positions: Record<string, { x: number; y: number }> = {}
      for (const [id, position] of Object.entries(value.positions)) {
        if (!isRecord(position) || typeof position.x !== "number" || typeof position.y !== "number") continue
        if (!Number.isFinite(position.x) || !Number.isFinite(position.y)) continue
        positions[id] = { x: position.x, y: position.y }
      }
      layouts[key] = {
        positions,
        savedAt: typeof value.savedAt === "number" ? value.savedAt : 0,
      }
    }
  }
  let structure: CachedGraphStructure | undefined
  if (isRecord(raw.structure) && typeof raw.structure.sourceHash === "string"
    && Array.isArray(raw.structure.nodes) && Array.isArray(raw.structure.edges)
    && Array.isArray(raw.structure.communities)) {
    const nodes: GraphNode[] = []
    for (const node of raw.structure.nodes as unknown[]) {
      if (!isRecord(node)
        || typeof node.id !== "string" || typeof node.label !== "string"
        || typeof node.type !== "string" || typeof node.path !== "string"
        || typeof node.linkCount !== "number" || typeof node.community !== "number") {
        // A structurally invalid cache would poison Sigma with garbage;
        // reject the whole structure so the next build rebuilds it.
        nodes.length = 0
        break
      }
      nodes.push(node as unknown as GraphNode)
    }
    const edges: GraphEdge[] = []
    for (const edge of raw.structure.edges as unknown[]) {
      if (!isRecord(edge)
        || typeof edge.source !== "string" || typeof edge.target !== "string"
        || typeof edge.weight !== "number" || !Number.isFinite(edge.weight)) {
        edges.length = 0
        break
      }
      edges.push(edge as unknown as GraphEdge)
    }
    const communities: CommunityInfo[] = []
    for (const community of raw.structure.communities as unknown[]) {
      if (!isRecord(community)
        || typeof community.id !== "number" || typeof community.nodeCount !== "number"
        || typeof community.cohesion !== "number" || typeof community.meanIntraDegree !== "number"
        || !Array.isArray(community.topNodes)
        || !community.topNodes.every((value) => typeof value === "string")) {
        communities.length = 0
        break
      }
      communities.push(community as unknown as CommunityInfo)
    }
    const nodeIds = new Set(nodes.map((node) => node.id))
    const communityIds = new Set(communities.map((community) => community.id))
    const shapeValid = nodes.length === 0
      ? edges.length === 0 && communities.length === 0
      : edges.every((edge) => nodeIds.has(edge.source) && nodeIds.has(edge.target))
        && nodes.every((node) => communityIds.has(node.community))
    if (shapeValid) {
      structure = {
        sourceHash: raw.structure.sourceHash,
        nodes, edges, communities,
        savedAt: typeof raw.structure.savedAt === "number" ? raw.structure.savedAt : 0,
      }
    }
  }
  return {
    version: GRAPH_CACHE_VERSION,
    parserVersion: GRAPH_PARSER_VERSION,
    projectId: raw.projectId,
    projectPath: typeof raw.projectPath === "string" ? raw.projectPath : "",
    entries,
    structure,
    layouts,
  }
}

async function loadCache(projectPath: string, projectId?: string): Promise<GraphCacheData | null> {
  const key = rootKey(projectPath)
  const state = cacheStore.get(key)
  if (state?.loaded) return state.data
  if (state?.loading) return state.loading
  if (!fsCacheAvailable()) return null
  const loading = (async () => {
    try {
      const raw = await fsCommands.readFile(cachePathFor(projectPath))
      const parsed: unknown = JSON.parse(raw)
      const normalized = normalizeCache(parsed, projectId)
      if (!normalized) return null
      const previousProjectPath = normalized.projectPath
      if (previousProjectPath && previousProjectPath !== key) {
        // Project folder moved: cached node paths follow the new root while
        // fingerprint metadata revalidates file contents.
        const prefix = `${previousProjectPath}/`
        if (normalized.structure) {
          normalized.structure.nodes = normalized.structure.nodes.map((node) => ({
            ...node,
            path: node.path.startsWith(prefix)
              ? `${key}/${node.path.slice(prefix.length)}`
              : node.path,
          }))
        }
      }
      normalized.projectPath = key
      return normalized
    } catch {
      return null
    }
  })()
  cacheStore.set(key, { data: state?.data ?? null, loading, loaded: false })
  const result = await loading
  const current = cacheStore.get(key)
  if (current?.loading === loading) {
    cacheStore.set(key, { data: result ?? current.data, loading: null, loaded: true })
  }
  return result
}

/** Serialize read-modify-write updates so layout/structure saves cannot race. */
export async function updateGraphCache(
  projectPath: string,
  projectId: string,
  updater: (draft: GraphCacheData) => void,
): Promise<void> {
  const key = rootKey(projectPath)
  const previous = writeChains.get(key) ?? Promise.resolve()
  const operation = previous.catch(() => {}).then(async () => {
    const existing = await loadCache(projectPath, projectId)
    const draft: GraphCacheData = existing
      ? structuredClone(existing)
      : {
          version: GRAPH_CACHE_VERSION,
          parserVersion: GRAPH_PARSER_VERSION,
          projectId,
          projectPath: key,
          entries: [],
          layouts: {},
        }
    draft.version = GRAPH_CACHE_VERSION
    draft.parserVersion = GRAPH_PARSER_VERSION
    draft.projectId = projectId
    draft.projectPath = key
    updater(draft)
    cacheStore.set(key, { data: draft, loading: null, loaded: true })
    if (!fsCacheAvailable()) return
    await persistGraphCache(projectPath, draft)
  })
  writeChains.set(key, operation)
  try { await operation }
  finally {
    if (writeChains.get(key) === operation) writeChains.delete(key)
  }
}

/**
 * Persist with bounded retries: while the ingest worker holds the project
 * lease the write endpoint answers 409, so one conflict during an active
 * task must not silently discard structure/layout persistence.
 */
async function persistGraphCache(projectPath: string, draft: GraphCacheData): Promise<void> {
  const payload = JSON.stringify(draft)
  for (let attempt = 0; ; attempt += 1) {
    try {
      await fsCommands.writeFileAtomic(cachePathFor(projectPath), payload)
      return
    } catch (error) {
      const status = (error as Error & { status?: number }).status
      if (status !== 409 || attempt >= 2) {
        console.warn("[graph-cache] failed to persist graph cache:", error)
        return
      }
      await new Promise((resolve) => setTimeout(resolve, 1_500 * (attempt + 1)))
    }
  }
}
export function graphCachePath(projectPath: string): string {
  return cachePathFor(projectPath)
}

function extractWikilinks(content: string): string[] {
  const links: string[] = []
  const regex = new RegExp(WIKILINK_REGEX.source, "g")
  let match: RegExpExecArray | null
  while ((match = regex.exec(content)) !== null) links.push(match[1].trim())
  return links
}

function extractRelated(frontmatter: Record<string, unknown> | null): string[] {
  const related = frontmatter?.related
  if (!Array.isArray(related)) return []
  return related
    .filter((value): value is string => typeof value === "string")
    .map((value) => value.trim().replace(/^\[\[|\]\]$/g, ""))
    .map((value) => value.split("|")[0].split("#")[0].replace(/\\/g, "/"))
    .map((value) => value.split("/").pop()?.replace(/\.md$/i, "") ?? "")
    .filter(Boolean)
}

function extractSources(frontmatter: Record<string, unknown> | null): string[] {
  const sources = frontmatter?.sources
  if (!Array.isArray(sources)) return []
  return sources
    .filter((value): value is string => typeof value === "string")
    .map((value) => value.trim())
    .filter(Boolean)
}

function extractTitle(
  content: string,
  fileName: string,
  frontmatter: Record<string, unknown> | null,
): string {
  const title = frontmatter?.title
  if (typeof title === "string" && title.trim()) return title.trim()
  const heading = content.match(/^#\s+(.+)$/m)
  if (heading) return heading[1].trim()
  return fileName.replace(/\.md$/, "").replace(/-/g, " ")
}

function extractType(frontmatter: Record<string, unknown> | null): string {
  const type = frontmatter?.type
  if (typeof type === "string" && type.trim()) return type.trim().toLowerCase()
  return "other"
}

export function parseGraphSource(
  content: string,
  fileName: string,
  relPath: string,
  size: number,
  mtimeNs: number,
): CachedGraphSource {
  const parsed = parseFrontmatter(content)
  const frontmatter = parsed.frontmatter as Record<string, unknown> | null
  return {
    relPath,
    fileName,
    id: fileName.replace(/\.md$/, ""),
    title: extractTitle(content, fileName, frontmatter),
    type: extractType(frontmatter),
    sources: extractSources(frontmatter),
    rawLinks: Array.from(new Set([...extractWikilinks(content), ...extractRelated(frontmatter)])),
    size,
    mtimeNs,
  }
}

function hashStrings(parts: readonly string[]): string {
  let hash = 2166136261
  for (const part of parts) {
    for (let i = 0; i < part.length; i += 1) {
      hash ^= part.charCodeAt(i)
      hash = Math.imul(hash, 16777619)
    }
    hash ^= 0xff
    hash = Math.imul(hash, 16777619)
  }
  return (hash >>> 0).toString(36)
}

function sourceHashFor(fingerprints: ReadonlyArray<{ relPath: string; size: number; mtimeNs: number }>): string {
  const lines = [...fingerprints]
    .sort((a, b) => a.relPath.localeCompare(b.relPath))
    .map((item) => `${item.relPath}\u0000${item.size}\u0000${item.mtimeNs}`)
  lines.unshift(`parser:${GRAPH_PARSER_VERSION}`)
  return hashStrings(lines)
}

function relPathFor(root: string, absolutePath: string): string {
  const normalized = normalizePath(absolutePath)
  if (normalized === root) return ""
  if (normalized.startsWith(`${root}/`)) return normalized.slice(root.length + 1)
  return normalized
}

function hydrateEntry(root: string, cached: CachedGraphSource): GraphSourceEntry {
  return { ...cached, path: `${root}/${cached.relPath}` }
}

function flattenMdFiles(nodes: readonly FileNode[]): FileNode[] {
  const files: FileNode[] = []
  for (const node of nodes) {
    if (node.is_dir && node.children) files.push(...flattenMdFiles(node.children))
    else if (!node.is_dir && node.name.endsWith(".md")) files.push(node)
  }
  return files
}

async function mapWithConcurrency<T, R>(
  values: readonly T[],
  limit: number,
  mapper: (value: T) => Promise<R>,
): Promise<R[]> {
  const results = new Array<R>(values.length)
  let cursor = 0
  const workers = Array.from({ length: Math.min(limit, values.length) }, async () => {
    while (cursor < values.length) {
      const index = cursor
      cursor += 1
      results[index] = await mapper(values[index])
    }
  })
  await Promise.all(workers)
  return results
}

async function loadFallbackEntries(root: string): Promise<GraphSourceEntry[]> {
  let tree: FileNode[]
  try {
    tree = await fsCommands.listDirectory(`${root}/wiki`)
  } catch {
    return []
  }
  const mdFiles = flattenMdFiles(tree)
  const parsed = await mapWithConcurrency(mdFiles, GRAPH_FILE_READ_CONCURRENCY, async (file) => {
    try {
      const content = await fsCommands.readFile(file.path)
      const relPath = relPathFor(root, file.path)
      const fileName = file.name
      const entry = parseGraphSource(content, fileName, relPath, file.size ?? 0, 0)
      return { ...entry, path: normalizePath(file.path) }
    } catch {
      return null
    }
  })
  return parsed.filter((entry): entry is GraphSourceEntry => entry !== null)
}

/**
 * Load parsed graph sources. Uses metadata + disk cache when available and
 * falls back to the original directory walk for tests/older servers.
 */
export async function loadGraphSources(
  projectPath: string,
  options: { projectId?: string; forceRefresh?: boolean } = {},
): Promise<GraphSourceLoadResult> {
  const root = normalizePath(projectPath)
  const projectId = options.projectId
  let metadata: fsCommands.GraphFileMetadata[] | null = null
  if (projectId && typeof fsCommands.getGraphMetadata === "function") {
    try {
      const files = await fsCommands.getGraphMetadata(projectId)
      if (Array.isArray(files)) metadata = files
    } catch {
      metadata = null
    }
  }

  if (!metadata) {
    const entries = await loadFallbackEntries(root)
    return {
      entries,
      sourceHash: hashStrings(entries.map((entry) => `${entry.relPath}:${entry.rawLinks.join(",")}`)),
      metadataAvailable: false,
      cache: null,
    }
  }

  const cache = await loadCache(root, projectId)
  const previousEntries = new Map<string, CachedGraphSource>()
  for (const entry of cache?.entries ?? []) previousEntries.set(entry.relPath, entry)
  const previousByRel = new Map(previousEntries)

  interface PendingFile {
    relPath: string
    fileName: string
    absolutePath: string
    size: number
    mtimeNs: number
  }
  const ordered: Array<{ fingerprint: { relPath: string; size: number; mtimeNs: number }; entry?: CachedGraphSource }> = []
  const pending: PendingFile[] = []

  for (const file of metadata) {
    if (!file.path) continue
    const normalizedPath = normalizePath(file.path)
    if (!normalizedPath.endsWith(".md")) continue
    const relPath = relPathFor(root, normalizedPath)
    if (!relPath || relPath.startsWith("..")) continue
    const fileName = relPath.split("/").pop() ?? relPath
    const size = typeof file.size === "number" ? file.size : 0
    const mtimeNs = typeof file.mtimeNs === "number" ? file.mtimeNs : 0
    const fingerprint = { relPath, size, mtimeNs }
    const cached = previousByRel.get(relPath)
    if (
      !options.forceRefresh
      && file.size !== null
      && file.mtimeNs !== null
      && cached
      && cached.size === size
      && cached.mtimeNs === mtimeNs
    ) {
      ordered.push({ fingerprint, entry: cached })
    } else {
      ordered.push({ fingerprint })
      pending.push({ relPath, fileName, absolutePath: normalizedPath, size, mtimeNs })
    }
  }

  const fresh = await mapWithConcurrency(pending, GRAPH_FILE_READ_CONCURRENCY, async (file) => {
    try {
      const content = await fsCommands.readFile(file.absolutePath)
      return parseGraphSource(content, file.fileName, file.relPath, file.size, file.mtimeNs)
    } catch {
      return null
    }
  })
  const freshByRel = new Map<string, CachedGraphSource>()
  for (const entry of fresh) {
    if (entry) freshByRel.set(entry.relPath, entry)
  }
  const entries: GraphSourceEntry[] = []
  const presentFingerprints: Array<{ relPath: string; size: number; mtimeNs: number }> = []
  for (const item of ordered) {
    const cached = item.entry ?? freshByRel.get(item.fingerprint.relPath)
    if (!cached) continue
    presentFingerprints.push(item.fingerprint)
    entries.push(hydrateEntry(root, cached))
  }
  const sourceHash = sourceHashFor(presentFingerprints)
  return { entries, sourceHash, metadataAvailable: true, cache }
}

/** Read the cached structure when it matches the current source fingerprints. */
export function getCachedGraphStructure(
  projectPath: string,
  sourceHash: string,
): CachedGraphStructure | null {
  const cached = cacheStore.get(rootKey(projectPath))?.data?.structure
  if (!cached || cached.sourceHash !== sourceHash) return null
  return cached
}

export function getCachedGraphLayout(
  projectPath: string,
  layoutKey: string,
): Record<string, { x: number; y: number }> | null {
  const cached = cacheStore.get(rootKey(projectPath))?.data?.layouts?.[layoutKey]
  return cached ? cached.positions : null
}

export async function saveGraphStructure(
  projectPath: string,
  projectId: string,
  input: {
    sourceHash: string
    entries: readonly GraphSourceEntry[]
    nodes: GraphNode[]
    edges: GraphEdge[]
    communities: CommunityInfo[]
  },
): Promise<void> {
  await updateGraphCache(projectPath, projectId, (draft) => {
    draft.entries = input.entries.map((entry) => ({
      relPath: entry.relPath,
      fileName: entry.fileName,
      id: entry.id,
      title: entry.title,
      type: entry.type,
      sources: entry.sources,
      rawLinks: entry.rawLinks,
      size: entry.size,
      mtimeNs: entry.mtimeNs,
    }))
    draft.structure = {
      sourceHash: input.sourceHash,
      nodes: input.nodes,
      edges: input.edges,
      communities: input.communities,
      savedAt: Date.now(),
    }
  })
}

export async function saveGraphLayout(
  projectPath: string,
  projectId: string,
  layoutKey: string,
  positions: Record<string, { x: number; y: number }>,
): Promise<void> {
  await updateGraphCache(projectPath, projectId, (draft) => {
    draft.layouts[layoutKey] = { positions, savedAt: Date.now() }
    const keys = Object.keys(draft.layouts)
    if (keys.length > MAX_LAYOUTS_PER_PROJECT) {
      keys
        .sort((a, b) => (draft.layouts[a]?.savedAt ?? 0) - (draft.layouts[b]?.savedAt ?? 0))
        .slice(0, keys.length - MAX_LAYOUTS_PER_PROJECT)
        .forEach((key) => { delete draft.layouts[key] })
    }
  })
}

export function clearGraphSourceCache(projectPath?: string): void {
  if (projectPath) {
    cacheStore.delete(rootKey(projectPath))
    writeChains.delete(rootKey(projectPath))
    return
  }
  cacheStore.clear()
  writeChains.clear()
}
