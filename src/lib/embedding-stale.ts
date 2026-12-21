/**
 * "配置已变更，向量库待重建" warning state.
 *
 * Set when the user changes vector-affecting embedding parameters and picks
 * "稍后手动重建"; cleared once a rebuild succeeds or the data is cleared.
 */

export interface EmbeddingStaleState {
  stale: boolean
  projectPath: string | null
}

let state: EmbeddingStaleState = { stale: false, projectPath: null }
const listeners = new Set<() => void>()

function emit(): void {
  for (const listener of listeners) listener()
}

export function getEmbeddingStaleState(): EmbeddingStaleState {
  return state
}

export function subscribeEmbeddingStale(listener: () => void): () => void {
  listeners.add(listener)
  return () => listeners.delete(listener)
}

export function markEmbeddingStale(projectPath?: string | null): void {
  state = {
    stale: true,
    projectPath: projectPath ? projectPath.replace(/\\/g, "/") : state.projectPath,
  }
  emit()
}

export function clearEmbeddingStale(): void {
  if (!state.stale && state.projectPath === null) return
  state = { stale: false, projectPath: null }
  emit()
}

export function resetEmbeddingStaleForTests(): void {
  state = { stale: false, projectPath: null }
  listeners.clear()
}
