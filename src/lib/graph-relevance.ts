import { normalizePath } from "@/lib/path-utils"
import { clearGraphSourceCache, loadGraphSources, type GraphSourceEntry } from "@/lib/graph-source-cache"

// ---------------------------------------------------------------------------
// Types
// ---------------------------------------------------------------------------

export interface RetrievalNode {
  readonly id: string
  readonly title: string
  readonly type: string
  readonly path: string
  readonly sources: readonly string[]
  readonly outLinks: ReadonlySet<string>
  readonly inLinks: ReadonlySet<string>
}

export interface RetrievalGraph {
  readonly nodes: ReadonlyMap<string, RetrievalNode>
  readonly dataVersion: number
}

// ---------------------------------------------------------------------------
// Constants
// ---------------------------------------------------------------------------

const MAX_CACHED_RETRIEVAL_GRAPHS = 2

const WEIGHTS = {
  directLink: 3.0,
  sourceOverlap: 4.0,
  commonNeighbor: 1.5,
  typeAffinity: 1.0,
} as const

const TYPE_AFFINITY: Record<string, Record<string, number>> = {
  entity: { concept: 1.2, entity: 0.8, source: 1.0, synthesis: 1.0, query: 0.8 },
  concept: { entity: 1.2, concept: 0.8, source: 1.0, synthesis: 1.2, query: 1.0 },
  source: { entity: 1.0, concept: 1.0, source: 0.5, query: 0.8, synthesis: 1.0 },
  query: { concept: 1.0, entity: 0.8, synthesis: 1.0, source: 0.8, query: 0.5 },
  synthesis: { concept: 1.2, entity: 1.0, source: 1.0, query: 1.0, synthesis: 0.8 },
}

// ---------------------------------------------------------------------------
// Module-level cache
// ---------------------------------------------------------------------------

const cachedGraphs = new Map<string, RetrievalGraph>()

// ---------------------------------------------------------------------------
// Target resolution (pure)
// ---------------------------------------------------------------------------

interface TargetResolver {
  readonly nodeIds: ReadonlySet<string>
  readonly aliases: ReadonlyMap<string, string>
}

function normalizeLinkKey(value: string): string {
  return value.toLowerCase().replace(/\s+/g, "-")
}

function buildTargetResolver(entries: readonly GraphSourceEntry[]): TargetResolver {
  const nodeIds = new Set<string>()
  const aliases = new Map<string, string>()
  for (const entry of entries) {
    nodeIds.add(entry.id)
    const normalized = normalizeLinkKey(entry.id)
    // Preserve the original directory-listing order for alias collisions.
    if (!aliases.has(normalized)) aliases.set(normalized, entry.id)
  }
  return { nodeIds, aliases }
}

function resolveTarget(raw: string, resolver: TargetResolver): string | null {
  if (resolver.nodeIds.has(raw)) return raw
  return resolver.aliases.get(normalizeLinkKey(raw)) ?? null
}

function getNeighbors(node: RetrievalNode): ReadonlySet<string> {
  const neighbors = new Set<string>()
  for (const id of node.outLinks) neighbors.add(id)
  for (const id of node.inLinks) neighbors.add(id)
  return neighbors
}

function getNodeDegree(node: RetrievalNode): number {
  return node.outLinks.size + node.inLinks.size
}

// ---------------------------------------------------------------------------
// Core API
// ---------------------------------------------------------------------------

export function buildRetrievalGraphFromEntries(
  entries: readonly GraphSourceEntry[],
  dataVersion: number = 0,
): RetrievalGraph {
  const targetResolver = buildTargetResolver(entries)

  const outLinksMap = new Map<string, Set<string>>()
  const inLinksMap = new Map<string, Set<string>>()
  for (const entry of entries) {
    if (!outLinksMap.has(entry.id)) outLinksMap.set(entry.id, new Set())
    if (!inLinksMap.has(entry.id)) inLinksMap.set(entry.id, new Set())
  }

  for (const entry of entries) {
    for (const linkTarget of entry.rawLinks) {
      const resolvedId = resolveTarget(linkTarget, targetResolver)
      if (resolvedId === null || resolvedId === entry.id) continue
      outLinksMap.get(entry.id)!.add(resolvedId)
      inLinksMap.get(resolvedId)!.add(entry.id)
    }
  }

  const nodes = new Map<string, RetrievalNode>()
  for (const entry of entries) {
    nodes.set(entry.id, {
      id: entry.id,
      title: entry.title || entry.fileName.replace(/\.md$/, "").replace(/-/g, " "),
      type: entry.type,
      path: entry.path,
      sources: Object.freeze([...entry.sources]),
      outLinks: Object.freeze(outLinksMap.get(entry.id) ?? new Set<string>()),
      inLinks: Object.freeze(inLinksMap.get(entry.id) ?? new Set<string>()),
    })
  }
  return { nodes, dataVersion }
}

export async function buildRetrievalGraph(
  projectPath: string,
  dataVersion: number = 0,
  preloadedEntries?: readonly GraphSourceEntry[],
): Promise<RetrievalGraph> {
  const normalizedProjectPath = normalizePath(projectPath)
  // Return cached if version matches (preloaded snapshots still go through
  // the same cache key because callers pass the current dataVersion).
  const cachedGraph = cachedGraphs.get(normalizedProjectPath)
  if (!preloadedEntries && cachedGraph?.dataVersion === dataVersion) {
    return cachedGraph
  }

  let entries = preloadedEntries
  if (!entries) {
    const loaded = await loadGraphSources(normalizedProjectPath)
    entries = loaded.entries
  }
  const graph = buildRetrievalGraphFromEntries(entries, dataVersion)
  cacheRetrievalGraph(normalizedProjectPath, graph)
  return graph
}

function cacheRetrievalGraph(projectPath: string, graph: RetrievalGraph): void {
  cachedGraphs.delete(projectPath)
  if (cachedGraphs.size >= MAX_CACHED_RETRIEVAL_GRAPHS) {
    const oldest = cachedGraphs.keys().next().value
    if (oldest) cachedGraphs.delete(oldest)
  }
  cachedGraphs.set(projectPath, graph)
}

export function calculateRelevance(
  nodeA: RetrievalNode,
  nodeB: RetrievalNode,
  graph: RetrievalGraph,
): number {
  if (nodeA.id === nodeB.id) return 0

  // Signal 1: Direct links (weight 3.0)
  const forwardLinks = nodeA.outLinks.has(nodeB.id) ? 1 : 0
  const backwardLinks = nodeB.outLinks.has(nodeA.id) ? 1 : 0
  const directLinkScore = (forwardLinks + backwardLinks) * WEIGHTS.directLink

  // Signal 2: Source overlap (weight 4.0)
  const sourcesA = new Set(nodeA.sources)
  let sharedSourceCount = 0
  for (const src of nodeB.sources) {
    if (sourcesA.has(src)) sharedSourceCount += 1
  }
  const sourceOverlapScore = sharedSourceCount * WEIGHTS.sourceOverlap

  // Signal 3: Common neighbors - Adamic-Adar (weight 1.5)
  const neighborsA = getNeighbors(nodeA)
  const neighborsB = getNeighbors(nodeB)
  let adamicAdar = 0
  for (const neighborId of neighborsA) {
    if (neighborsB.has(neighborId)) {
      const neighbor = graph.nodes.get(neighborId)
      if (neighbor) {
        const degree = getNodeDegree(neighbor)
        adamicAdar += 1 / Math.log(Math.max(degree, 2))
      }
    }
  }
  const commonNeighborScore = adamicAdar * WEIGHTS.commonNeighbor

  // Signal 4: Type affinity (weight 1.0)
  const affinityMap = TYPE_AFFINITY[nodeA.type]
  const typeAffinityScore = (affinityMap?.[nodeB.type] ?? 0.5) * WEIGHTS.typeAffinity

  return directLinkScore + sourceOverlapScore + commonNeighborScore + typeAffinityScore
}

export function getRelatedNodes(
  nodeId: string,
  graph: RetrievalGraph,
  limit: number = 5,
): ReadonlyArray<{ node: RetrievalNode; relevance: number }> {
  const sourceNode = graph.nodes.get(nodeId)
  if (!sourceNode) return []

  const scored: Array<{ node: RetrievalNode; relevance: number }> = []
  for (const [id, node] of graph.nodes) {
    if (id === nodeId) continue
    const relevance = calculateRelevance(sourceNode, node, graph)
    if (relevance > 0) {
      scored.push({ node, relevance })
    }
  }

  scored.sort((a, b) => b.relevance - a.relevance)
  return scored.slice(0, limit)
}

export function clearGraphCache(): void {
  cachedGraphs.clear()
  clearGraphSourceCache()
}
