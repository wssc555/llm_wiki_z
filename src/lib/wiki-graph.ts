import type { GraphSourceEntry } from "./graph-source-cache"
import {
  getCachedGraphStructure,
  loadGraphSources,
  saveGraphStructure,
} from "./graph-source-cache"
import { buildRetrievalGraph, calculateRelevance } from "./graph-relevance"
import { normalizePath } from "@/lib/path-utils"
import { detectCommunities } from "./wiki-graph-analysis"

export interface GraphNode {
  id: string
  label: string
  type: string
  path: string
  linkCount: number // inbound + outbound
  community: number // community id from Louvain detection
}

export interface GraphEdge {
  source: string
  target: string
  weight: number // relevance score between source and target
}

export interface CommunityInfo {
  id: number
  nodeCount: number
  cohesion: number // intra-community edge density
  meanIntraDegree: number // average internal links per page; scale-independent
  topNodes: string[] // top nodes by linkCount (labels)
}

export interface WikiGraphResult {
  nodes: GraphNode[]
  edges: GraphEdge[]
  communities: CommunityInfo[]
}

export interface BuildWikiGraphOptions {
  /** Stable project identifier; enables disk persistence/validation. */
  projectId?: string
  /** Bypass cached entries/structure (e.g. manual refresh). */
  forceRefresh?: boolean
}

const COMMUNITY_WORKER_THRESHOLD = 500
const MAX_CACHED_PROJECT_GRAPHS = 2
const graphCache = new Map<string, { dataVersion: number; result: WikiGraphResult }>()
const graphBuilds = new Map<string, Promise<WikiGraphResult>>()
const buildSequences = new Map<string, number>()

async function analyzeCommunities(
  nodes: { id: string; label: string; linkCount: number }[],
  edges: GraphEdge[],
): Promise<{ assignments: Map<string, number>; communities: CommunityInfo[] }> {
  if (nodes.length < COMMUNITY_WORKER_THRESHOLD || typeof Worker === "undefined") {
    return detectCommunities(nodes, edges)
  }

  return new Promise((resolve, reject) => {
    const worker = new Worker(
      new URL("./wiki-graph-analysis.worker.ts", import.meta.url),
      { type: "module" },
    )
    worker.onmessage = (event: MessageEvent<{
      assignments: [string, number][]
      communities: CommunityInfo[]
    }>) => {
      worker.terminate()
      resolve({
        assignments: new Map(event.data.assignments),
        communities: event.data.communities,
      })
    }
    worker.onerror = (event) => {
      worker.terminate()
      reject(new Error(event.message || "Knowledge graph analysis worker failed"))
    }
    worker.postMessage({ nodes, edges })
  })
}

function targetAliases(value: string): string[] {
  const lower = value.toLowerCase()
  return [value, lower, lower.replace(/\s+/g, "-")]
}

function buildTargetIndex(nodeIds: Iterable<string>): Map<string, string> {
  const ids = Array.from(nodeIds)
  const index = new Map<string, string>()
  // Exact IDs must win over case-folded aliases. On a case-sensitive
  // filesystem, Foo.md and foo.md are distinct pages and [[foo]] must retain
  // the reader's exact-match behavior.
  for (const id of ids) index.set(id, id)
  for (const id of ids) {
    for (const alias of targetAliases(id).slice(1)) {
      if (!index.has(alias)) index.set(alias, id)
    }
  }
  return index
}

function resolveTarget(
  raw: string,
  targetIndex: ReadonlyMap<string, string>,
): string | null {
  for (const alias of targetAliases(raw)) {
    const target = targetIndex.get(alias)
    if (target) return target
  }
  return null
}

async function buildFromEntries(
  entries: readonly GraphSourceEntry[],
  projectPath: string,
): Promise<WikiGraphResult> {
  if (entries.length === 0) return { nodes: [], edges: [], communities: [] }
  const nodeMap = new Map<
    string,
    { id: string; label: string; type: string; path: string; links: string[] }
  >()
  for (const entry of entries) {
    nodeMap.set(entry.id, {
      id: entry.id,
      label: entry.title,
      type: entry.type,
      path: entry.path,
      links: entry.rawLinks,
    })
  }

  // Filter out query nodes (research results, saved chat answers) — they are
  // intermediate artifacts, not knowledge structure. The entities/concepts
  // extracted from them via auto-ingest are what belong in the graph.
  const HIDDEN_TYPES = new Set(["query"])
  for (const [id, node] of nodeMap) {
    if (HIDDEN_TYPES.has(node.type)) nodeMap.delete(id)
  }

  const linkCounts = new Map<string, number>()
  for (const [id] of nodeMap) linkCounts.set(id, 0)

  const rawEdges: GraphEdge[] = []
  const targetIndex = buildTargetIndex(nodeMap.keys())
  for (const [sourceId, nodeData] of nodeMap) {
    for (const targetRaw of nodeData.links) {
      const targetId = resolveTarget(targetRaw, targetIndex)
      if (targetId === null) continue
      if (targetId === sourceId) continue
      rawEdges.push({ source: sourceId, target: targetId, weight: 1 })
      linkCounts.set(sourceId, (linkCounts.get(sourceId) ?? 0) + 1)
      linkCounts.set(targetId, (linkCounts.get(targetId) ?? 0) + 1)
    }
  }

  // Deduplicate edges (undirected uniqueness, first direction wins).
  const seenEdges = new Set<string>()
  const dedupedEdges: { source: string; target: string }[] = []
  for (const edge of rawEdges) {
    const key = `${edge.source}:::${edge.target}`
    const reverseKey = `${edge.target}:::${edge.source}`
    if (!seenEdges.has(key) && !seenEdges.has(reverseKey)) {
      seenEdges.add(key)
      dedupedEdges.push(edge)
    }
  }

  // Calculate relevance weights from the shared retrieval graph.
  let retrievalGraph: Awaited<ReturnType<typeof buildRetrievalGraph>> | null = null
  try {
    const { useWikiStore } = await import("@/stores/wiki-store")
    const dv = useWikiStore.getState().dataVersion
    retrievalGraph = await buildRetrievalGraph(projectPath, dv, entries)
  } catch {
    // Keep the graph available with neutral weights if relevance enrichment fails.
  }

  const edges: GraphEdge[] = dedupedEdges.map((edge) => {
    let weight = 1
    if (retrievalGraph) {
      const nodeA = retrievalGraph.nodes.get(edge.source)
      const nodeB = retrievalGraph.nodes.get(edge.target)
      if (nodeA && nodeB) weight = calculateRelevance(nodeA, nodeB, retrievalGraph)
    }
    return { source: edge.source, target: edge.target, weight }
  })

  const prelimNodes = Array.from(nodeMap.values()).map((node) => ({
    id: node.id,
    label: node.label,
    linkCount: linkCounts.get(node.id) ?? 0,
  }))
  const { assignments, communities } = await analyzeCommunities(prelimNodes, edges).catch(
    () => detectCommunities(prelimNodes, edges),
  )
  const nodes: GraphNode[] = Array.from(nodeMap.values()).map((node) => ({
    id: node.id,
    label: node.label,
    type: node.type,
    path: node.path,
    linkCount: linkCounts.get(node.id) ?? 0,
    community: assignments.get(node.id) ?? 0,
  }))
  return { nodes, edges, communities }
}

async function loadOrBuild(
  normalizedProjectPath: string,
  options: BuildWikiGraphOptions,
): Promise<WikiGraphResult> {
  // Capture the build order before any await so a slow older build cannot
  // overwrite the cache written by a newer build that finishes first.
  const buildSequence = (buildSequences.get(normalizedProjectPath) ?? 0) + 1
  buildSequences.set(normalizedProjectPath, buildSequence)
  // GraphView passes the registry project id; accepted two-argument callers
  // still get durable cache isolation via a path-derived identity.
  const cacheProjectId = options.projectId ?? `path:${normalizedProjectPath}`
  const loaded = await loadGraphSources(normalizedProjectPath, {
    projectId: options.projectId,
    forceRefresh: options.forceRefresh,
  })

  // Hot load: fingerprints match the cached structure, no page contents read.
  if (loaded.metadataAvailable && !options.forceRefresh) {
    const cached = getCachedGraphStructure(normalizedProjectPath, loaded.sourceHash)
    if (cached) {
      return { nodes: cached.nodes, edges: cached.edges, communities: cached.communities }
    }
  }

  const result = await buildFromEntries(loaded.entries, normalizedProjectPath)

  if (
    loaded.metadataAvailable
    && buildSequences.get(normalizedProjectPath) === buildSequence
  ) {
    // Only the latest build for this project commits to disk, so a slow
    // older build cannot overwrite a newer structure.
    await saveGraphStructure(normalizedProjectPath, cacheProjectId, {
      sourceHash: loaded.sourceHash,
      entries: loaded.entries,
      nodes: result.nodes,
      edges: result.edges,
      communities: result.communities,
    })
  }
  return result
}

export async function buildWikiGraph(
  projectPath: string,
  dataVersion?: number,
  options: BuildWikiGraphOptions = {},
): Promise<WikiGraphResult> {
  const normalizedProjectPath = normalizePath(projectPath)
  if (dataVersion !== undefined && !options.forceRefresh) {
    const cached = graphCache.get(normalizedProjectPath)
    if (cached?.dataVersion === dataVersion) return cached.result
  }

  const buildKey = `${normalizedProjectPath}\u0000${dataVersion ?? "uncached"}\u0000${options.forceRefresh ? "force" : "cached"}`
  const pending = graphBuilds.get(buildKey)
  if (pending) return pending
  const build = loadOrBuild(normalizedProjectPath, options)
  graphBuilds.set(buildKey, build)
  let result: WikiGraphResult
  try {
    result = await build
  } finally {
    graphBuilds.delete(buildKey)
  }
  if (dataVersion !== undefined) {
    const cached = graphCache.get(normalizedProjectPath)
    // An older build may finish after a newer dataVersion. Never let it
    // replace the newer cached graph.
    if (!cached || cached.dataVersion <= dataVersion) {
      if (!cached && graphCache.size >= MAX_CACHED_PROJECT_GRAPHS) {
        const oldestProject = graphCache.keys().next().value
        if (oldestProject) graphCache.delete(oldestProject)
      }
      graphCache.set(normalizedProjectPath, { dataVersion, result })
    }
  }
  return result
}
