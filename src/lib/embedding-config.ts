/**
 * Embedding configuration contract + migration for local/cloud modes.
 *
 * Migration rules (design §5.4), judged in order when app-state.json is read:
 *  1. Key missing (never configured) → recommended local preset:
 *     `mode: "local"`, `enabled: false`, nomic-embed-text @ 768, cn-mirror.
 *  2. Key present (with or without `mode`) → existing user: a missing `mode`
 *     becomes `"cloud"`; every other field is kept as-is.
 */

import type {
  EmbeddingConfig,
  EmbeddingMode,
  EmbeddingModelSource,
  LocalEmbeddingConfig,
  LocalEmbeddingModelId,
} from "@/stores/wiki-store"
import { clampUserConcurrency } from "@/lib/concurrency-limits"

export const LOCAL_EMBEDDING_MODEL_IDS: LocalEmbeddingModelId[] = [
  "nomic-embed-text",
  "bge-m3",
  "embeddinggemma-2",
]

export const EMBEDDING_MODEL_SOURCES: EmbeddingModelSource[] = ["cn-mirror", "official"]

export interface LocalEmbeddingModelSpec {
  id: LocalEmbeddingModelId
  label: string
  repoId: string
  repoUrl: string
  mirrorUrl: string
  nativeDim: number
  /** MRL dimensions selectable in the UI; bge-m3 has none (fixed nativeDim). */
  dimensionOptions: number[]
  maxChunkTokens: number
  approxSizeMb: number
  license: string
  description: string
}

/** Static fallback specs mirroring backend `MODEL_REGISTRY`. */
export const LOCAL_EMBEDDING_MODEL_SPECS: Record<LocalEmbeddingModelId, LocalEmbeddingModelSpec> = {
  "nomic-embed-text": {
    id: "nomic-embed-text",
    label: "nomic-embed-text",
    repoId: "nomic-ai/nomic-embed-text-v1.5",
    repoUrl: "https://huggingface.co/nomic-ai/nomic-embed-text-v1.5",
    mirrorUrl: "https://hf-mirror.com/nomic-ai/nomic-embed-text-v1.5",
    nativeDim: 768,
    dimensionOptions: [256, 512, 768],
    maxChunkTokens: 8192,
    approxSizeMb: 500,
    license: "Apache-2.0",
    description: "Fast general-purpose embedding model (recommended).",
  },
  "bge-m3": {
    id: "bge-m3",
    label: "bge-m3",
    repoId: "BAAI/bge-m3",
    repoUrl: "https://huggingface.co/BAAI/bge-m3",
    mirrorUrl: "https://hf-mirror.com/BAAI/bge-m3",
    nativeDim: 1024,
    dimensionOptions: [1024],
    maxChunkTokens: 8192,
    approxSizeMb: 2100,
    license: "MIT",
    description: "Strong multilingual (incl. Chinese) retrieval model, fixed 1024 dims.",
  },
  "embeddinggemma-2": {
    id: "embeddinggemma-2",
    label: "EmbeddingGemma 2",
    repoId: "google/embeddinggemma-2",
    repoUrl: "https://huggingface.co/google/embeddinggemma-2",
    mirrorUrl: "https://hf-mirror.com/google/embeddinggemma-2",
    nativeDim: 768,
    dimensionOptions: [128, 256, 512, 768],
    maxChunkTokens: 8192,
    approxSizeMb: 1500,
    license: "Apache-2.0",
    description: "Google EmbeddingGemma 2 (Gemma 4 based, MRL 128-768).",
  },
}

export const DEFAULT_LOCAL_EMBEDDING_MODEL: LocalEmbeddingModelId = "nomic-embed-text"
export const DEFAULT_LOCAL_MODEL_DIMENSION = 768

export function isLocalEmbeddingModelId(value: unknown): value is LocalEmbeddingModelId {
  return typeof value === "string"
    && (LOCAL_EMBEDDING_MODEL_IDS as string[]).includes(value)
}

export function isEmbeddingModelSource(value: unknown): value is EmbeddingModelSource {
  return value === "official" || value === "cn-mirror"
}

export function isEmbeddingMode(value: unknown): value is EmbeddingMode {
  return value === "local" || value === "cloud"
}

export function getLocalModelSpec(modelId: string): LocalEmbeddingModelSpec {
  return LOCAL_EMBEDDING_MODEL_SPECS[
    (isLocalEmbeddingModelId(modelId) ? modelId : DEFAULT_LOCAL_EMBEDDING_MODEL)
  ]
}

/**
 * Keep a dimension only when the MRL model supports it; otherwise snap to the
 * nearest supported dimension — mirroring the backend `normalize_dimension`
 * so a hand-edited/imported config displays exactly what the server embeds.
 * Ties pick the smaller option (Python `min()` is stable, options ascending).
 */
export function normalizeLocalDimension(modelId: LocalEmbeddingModelId, dimension: unknown): number {
  const spec = LOCAL_EMBEDDING_MODEL_SPECS[modelId]
  if (typeof dimension !== "number" || !Number.isFinite(dimension)) return spec.nativeDim
  const value = Math.floor(dimension)
  if (spec.dimensionOptions.length === 1) return spec.nativeDim
  if (value <= 0 || value > spec.nativeDim) return spec.nativeDim
  if (spec.dimensionOptions.includes(value)) return value
  return spec.dimensionOptions.reduce((best, candidate) =>
    Math.abs(candidate - value) < Math.abs(best - value) ? candidate : best,
  )
}

export function normalizeLocalEmbeddingConfig(
  raw: Partial<LocalEmbeddingConfig> | undefined,
  fallback?: Partial<LocalEmbeddingConfig>,
): LocalEmbeddingConfig {
  const modelCandidate = raw?.model ?? fallback?.model
  const model: LocalEmbeddingModelId = isLocalEmbeddingModelId(modelCandidate)
    ? modelCandidate
    : DEFAULT_LOCAL_EMBEDDING_MODEL
  const dimCandidate = raw?.dimension ?? fallback?.dimension
  const sourceCandidate = raw?.modelSource ?? fallback?.modelSource
  return {
    model,
    dimension: normalizeLocalDimension(model, dimCandidate),
    modelSource: isEmbeddingModelSource(sourceCandidate) ? sourceCandidate : "cn-mirror",
  }
}

/** Recommended local preset for a brand-new installation (search stays off). */
export function defaultLocalEmbeddingConfig(): EmbeddingConfig {
  return {
    mode: "local",
    enabled: false,
    endpoint: "",
    apiKey: "",
    model: "",
    outputDimensionality: undefined,
    maxChunkChars: 1000,
    overlapChunkChars: 200,
    concurrency: 1,
    batchSize: 1,
    extraHeaders: undefined,
    local: {
      model: DEFAULT_LOCAL_EMBEDDING_MODEL,
      dimension: DEFAULT_LOCAL_MODEL_DIMENSION,
      modelSource: "cn-mirror",
    },
  }
}

/**
 * Migrate a stored `embeddingConfig` value. `raw` being `null`/`undefined`
 * means the key was never written (fresh install).
 */
export function migrateEmbeddingConfig(
  raw: Partial<EmbeddingConfig> | null | undefined,
): EmbeddingConfig {
  if (!raw || typeof raw !== "object") return defaultLocalEmbeddingConfig()
  const mode: EmbeddingMode = isEmbeddingMode(raw.mode) ? raw.mode : "cloud"
  const local = normalizeLocalEmbeddingConfig(raw.local)
  return {
    ...raw,
    mode,
    enabled: raw.enabled === true,
    endpoint: typeof raw.endpoint === "string" ? raw.endpoint : "",
    apiKey: typeof raw.apiKey === "string" ? raw.apiKey : "",
    model: typeof raw.model === "string" ? raw.model : "",
    // Existing cloud users keep all their values untouched; local only gains
    // its normalized sub-object.
    ...(mode === "local" ? { local } : {}),
  }
}

/** Normalize a config right before persisting (save / config import). */
export function normalizeEmbeddingConfig(config: EmbeddingConfig): EmbeddingConfig {
  const mode: EmbeddingMode = isEmbeddingMode(config.mode) ? config.mode : "cloud"
  const normalized: EmbeddingConfig = {
    ...config,
    mode,
    enabled: config.enabled === true,
    endpoint: typeof config.endpoint === "string" ? config.endpoint : "",
    apiKey: typeof config.apiKey === "string" ? config.apiKey : "",
    model: typeof config.model === "string" ? config.model : "",
  }
  if (mode === "local") {
    normalized.local = normalizeLocalEmbeddingConfig(config.local)
  }
  return normalized
}

export interface EmbeddingDraftShape {
  embeddingEnabled: boolean
  embeddingMode?: EmbeddingMode
  embeddingEndpoint: string
  embeddingApiKey: string
  embeddingModel: string
  embeddingOutputDimensionality?: number
  embeddingLocalModel?: LocalEmbeddingModelId
  embeddingLocalDimension?: number
  embeddingModelSource?: EmbeddingModelSource
  embeddingMaxChunkChars?: number
  embeddingOverlapChunkChars?: number
  embeddingConcurrency: number
  embeddingBatchSize: number
  embeddingExtraHeaders: Record<string, string>
}

export function embeddingConfigFromDraft(draft: EmbeddingDraftShape): EmbeddingConfig {
  const mode: EmbeddingMode = isEmbeddingMode(draft.embeddingMode) ? draft.embeddingMode : "cloud"
  const config: EmbeddingConfig = {
    mode,
    enabled: draft.embeddingEnabled,
    endpoint: draft.embeddingEndpoint,
    apiKey: draft.embeddingApiKey,
    model: draft.embeddingModel,
    outputDimensionality: draft.embeddingOutputDimensionality,
    maxChunkChars: draft.embeddingMaxChunkChars,
    overlapChunkChars: draft.embeddingOverlapChunkChars,
    concurrency: clampUserConcurrency(draft.embeddingConcurrency || 1),
    batchSize: Math.max(1, Math.min(64, Math.floor(draft.embeddingBatchSize || 1))),
    extraHeaders: draft.embeddingExtraHeaders,
  }
  if (mode === "local") {
    config.local = normalizeLocalEmbeddingConfig({
      model: draft.embeddingLocalModel,
      dimension: draft.embeddingLocalDimension,
      modelSource: draft.embeddingModelSource,
    })
  }
  return config
}

/**
 * Does saving this config invalidate the existing vector index?
 * Only mode / model / dimension / chunking changes count — download source,
 * concurrency and batch size never require a rebuild.
 */
export function embeddingConfigsAffectVectors(
  previous: EmbeddingConfig | null | undefined,
  next: EmbeddingConfig,
): boolean {
  if (!previous) return false
  const prev = normalizeEmbeddingConfig(previous)
  const curr = normalizeEmbeddingConfig(next)
  const prevMode = prev.mode ?? "cloud"
  const currMode = curr.mode ?? "cloud"
  if (prevMode !== currMode) return true
  if (prevMode === "local") {
    if ((prev.local?.model ?? "") !== (curr.local?.model ?? "")) return true
    if ((prev.local?.dimension ?? 0) !== (curr.local?.dimension ?? 0)) return true
  } else {
    if ((prev.model ?? "").trim() !== (curr.model ?? "").trim()) return true
    if ((prev.outputDimensionality ?? 0) !== (curr.outputDimensionality ?? 0)) return true
  }
  if ((prev.maxChunkChars ?? 1000) !== (curr.maxChunkChars ?? 1000)) return true
  if ((prev.overlapChunkChars ?? 200) !== (curr.overlapChunkChars ?? 200)) return true
  return false
}
