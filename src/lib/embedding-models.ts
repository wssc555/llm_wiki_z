/**
 * Client for the local embedding-model status / download endpoints.
 *
 * Mirrors `src/lib/pdf-engine-status.ts`: the settings page polls
 * `embedding_models_status` every 1.5 s while a download is running. The same
 * module keeps a small readiness cache so synchronous front-end paths (ingest
 * gating) can ask whether the selected local model is on disk.
 */

import { invoke } from "@/lib/transport"
import type { EmbeddingModelSource, LocalEmbeddingModelId } from "@/stores/wiki-store"
import type { LocalEmbeddingModelSpec } from "@/lib/embedding-config"

export type { LocalEmbeddingModelSpec }

export type EmbeddingDownloadState = "pending" | "running" | "done" | "failed" | "cancelled"

export interface EmbeddingDownloadTask {
  model: string
  source: string
  state: EmbeddingDownloadState
  percent: number
  message: string
  error: string
  startedAt: number
  finishedAt: number | null
}

export interface EmbeddingModelStatus {
  id: LocalEmbeddingModelId
  spec: LocalEmbeddingModelSpec
  installed: boolean
  modelsReady: boolean
  downloading: boolean
  percent: number
  message: string
  error: string
  download: EmbeddingDownloadTask | null
}

interface StatusResponse {
  ok?: boolean
  models?: EmbeddingModelStatus[]
  modelIds?: string[]
  sources?: string[]
  defaultModel?: string
}

const readinessCache = new Map<string, boolean>()

function rememberStatuses(models: EmbeddingModelStatus[]): void {
  for (const model of models) {
    if (model && typeof model.id === "string") {
      readinessCache.set(model.id, Boolean(model.modelsReady ?? model.installed))
    }
  }
}

export function getCachedLocalModelReady(modelId: string): boolean | undefined {
  return readinessCache.get(modelId)
}

export function setCachedLocalModelReady(modelId: string, ready: boolean): void {
  readinessCache.set(modelId, ready)
}

export function resetLocalModelReadinessCacheForTests(): void {
  readinessCache.clear()
}

/** Status + specs of all three local embedding models. */
export async function fetchEmbeddingModelStatus(): Promise<EmbeddingModelStatus[]> {
  const response = await invoke<StatusResponse>("embedding_models_status")
  const models = Array.isArray(response?.models) ? response.models : []
  rememberStatuses(models)
  return models
}

/** Cached readiness; queries the service once when the model is unknown. */
export async function isLocalEmbeddingModelReady(
  modelId: LocalEmbeddingModelId | string,
): Promise<boolean> {
  const cached = readinessCache.get(modelId)
  if (cached !== undefined) return cached
  try {
    const models = await fetchEmbeddingModelStatus()
    const match = models.find((model) => model.id === modelId)
    const ready = Boolean(match?.modelsReady ?? match?.installed)
    readinessCache.set(modelId, ready)
    return ready
  } catch {
    return false
  }
}

export async function startEmbeddingModelDownload(
  model: LocalEmbeddingModelId,
  source: EmbeddingModelSource,
): Promise<EmbeddingDownloadTask> {
  const response = await invoke<{ task?: EmbeddingDownloadTask }>(
    "embedding_model_download",
    { model, source },
  )
  return (
    response?.task ?? {
      model,
      source,
      state: "pending",
      percent: 0,
      message: "",
      error: "",
      startedAt: Date.now(),
      finishedAt: null,
    }
  )
}

export async function fetchEmbeddingModelProgress(
  model: LocalEmbeddingModelId,
): Promise<EmbeddingDownloadTask | null> {
  const response = await invoke<{ task?: EmbeddingDownloadTask | null }>(
    "embedding_model_progress",
    { model },
  )
  return response?.task ?? null
}

export async function cancelEmbeddingModelDownload(
  model: LocalEmbeddingModelId,
): Promise<EmbeddingDownloadTask | null> {
  const response = await invoke<{ task?: EmbeddingDownloadTask | null }>(
    "embedding_model_cancel",
    { model },
  )
  return response?.task ?? null
}
