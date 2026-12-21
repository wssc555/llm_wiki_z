import { describe, expect, it } from "vitest"
import {
  DEFAULT_LOCAL_EMBEDDING_MODEL,
  LOCAL_EMBEDDING_MODEL_IDS,
  defaultLocalEmbeddingConfig,
  embeddingConfigFromDraft,
  embeddingConfigsAffectVectors,
  migrateEmbeddingConfig,
  normalizeLocalDimension,
  type EmbeddingDraftShape,
} from "./embedding-config"
import type { EmbeddingConfig } from "@/stores/wiki-store"

const cloudConfig: EmbeddingConfig = {
  enabled: true,
  endpoint: "https://api.example.com/v1/embeddings",
  apiKey: "sk-test",
  model: "text-embedding-3-small",
  outputDimensionality: 1024,
  maxChunkChars: 1200,
  overlapChunkChars: 150,
  concurrency: 2,
  batchSize: 8,
}

describe("embedding config migration", () => {
  it("missing key migrates to the recommended local preset with search disabled", () => {
    const migrated = migrateEmbeddingConfig(null)
    expect(migrated.mode).toBe("local")
    expect(migrated.enabled).toBe(false)
    expect(migrated.local).toEqual({
      model: DEFAULT_LOCAL_EMBEDDING_MODEL,
      dimension: 768,
      modelSource: "cn-mirror",
    })
    expect(migrated.maxChunkChars).toBe(1000)
    expect(migrated.overlapChunkChars).toBe(200)
  })

  it("existing config without mode becomes cloud with all fields preserved", () => {
    const migrated = migrateEmbeddingConfig({ ...cloudConfig })
    expect(migrated.mode).toBe("cloud")
    expect(migrated.enabled).toBe(true)
    expect(migrated.endpoint).toBe(cloudConfig.endpoint)
    expect(migrated.apiKey).toBe(cloudConfig.apiKey)
    expect(migrated.model).toBe(cloudConfig.model)
    expect(migrated.outputDimensionality).toBe(1024)
    expect(migrated.maxChunkChars).toBe(1200)
    expect(migrated.local).toBeUndefined()
  })

  it("existing local config keeps its values and fills missing local defaults", () => {
    const migrated = migrateEmbeddingConfig({
      mode: "local",
      enabled: true,
      endpoint: "",
      apiKey: "",
      model: "",
      local: { model: "bge-m3", dimension: 1024 } as never,
    })
    expect(migrated.mode).toBe("local")
    expect(migrated.local).toEqual({
      model: "bge-m3",
      dimension: 1024,
      modelSource: "cn-mirror",
    })
  })
})

describe("local dimension options", () => {
  it("keeps valid MRL dimensions and falls back to native", () => {
    expect(normalizeLocalDimension("nomic-embed-text", 256)).toBe(256)
    expect(normalizeLocalDimension("nomic-embed-text", 999)).toBe(768)
    // bge-m3 is not an MRL model.
    expect(normalizeLocalDimension("bge-m3", 512)).toBe(1024)
    expect(normalizeLocalDimension("embeddinggemma-2", 128)).toBe(128)
  })

  it("snaps unsupported values to the nearest supported dimension (backend parity)", () => {
    // Mirrors backend `normalize_dimension`: 300 → nearest MRL dim (256).
    expect(normalizeLocalDimension("nomic-embed-text", 300)).toBe(256)
    // 640 is equidistant from 512 and 768; ties pick the smaller one.
    expect(normalizeLocalDimension("nomic-embed-text", 640)).toBe(512)
    // Ties pick the smaller option: 192 sits between 128 and 256.
    expect(normalizeLocalDimension("embeddinggemma-2", 192)).toBe(128)
    expect(normalizeLocalDimension("embeddinggemma-2", 600)).toBe(512)
  })

  it("lists exactly three local models", () => {
    expect(LOCAL_EMBEDDING_MODEL_IDS).toEqual([
      "nomic-embed-text",
      "bge-m3",
      "embeddinggemma-2",
    ])
  })
})

describe("draft conversion", () => {
  const baseDraft: EmbeddingDraftShape = {
    embeddingEnabled: true,
    embeddingMode: "local",
    embeddingEndpoint: "https://cloud.example/v1/embeddings",
    embeddingApiKey: "secret",
    embeddingModel: "text-embedding-3-small",
    embeddingOutputDimensionality: 1024,
    embeddingLocalModel: "embeddinggemma-2",
    embeddingLocalDimension: 256,
    embeddingModelSource: "official",
    embeddingMaxChunkChars: 800,
    embeddingOverlapChunkChars: 100,
    embeddingConcurrency: 3,
    embeddingBatchSize: 16,
    embeddingExtraHeaders: {},
  }

  it("builds a local config from local draft fields", () => {
    const cfg = embeddingConfigFromDraft(baseDraft)
    expect(cfg.mode).toBe("local")
    expect(cfg.enabled).toBe(true)
    expect(cfg.local).toEqual({
      model: "embeddinggemma-2",
      dimension: 256,
      modelSource: "official",
    })
    expect(cfg.maxChunkChars).toBe(800)
    expect(cfg.overlapChunkChars).toBe(100)
    expect(cfg.concurrency).toBe(3)
    expect(cfg.batchSize).toBe(16)
  })

  it("keeps cloud fields untouched in cloud mode", () => {
    const cfg = embeddingConfigFromDraft({ ...baseDraft, embeddingMode: "cloud" })
    expect(cfg.mode).toBe("cloud")
    expect(cfg.endpoint).toBe(baseDraft.embeddingEndpoint)
    expect(cfg.model).toBe(baseDraft.embeddingModel)
    expect(cfg.outputDimensionality).toBe(1024)
    expect(cfg.local).toBeUndefined()
  })
})

describe("vector-affecting changes", () => {
  const localA: EmbeddingConfig = {
    ...defaultLocalEmbeddingConfig(),
    enabled: true,
  }

  it("ignores source, concurrency and batch size changes", () => {
    expect(
      embeddingConfigsAffectVectors(localA, {
        ...localA,
        concurrency: 8,
        batchSize: 32,
        local: { ...localA.local!, modelSource: "official" },
      }),
    ).toBe(false)
  })

  it("detects mode, model, dimension and chunking changes", () => {
    expect(embeddingConfigsAffectVectors(localA, { ...localA, mode: "cloud" })).toBe(true)
    expect(
      embeddingConfigsAffectVectors(localA, {
        ...localA,
        local: { ...localA.local!, model: "bge-m3", dimension: 1024 },
      }),
    ).toBe(true)
    expect(
      embeddingConfigsAffectVectors(localA, {
        ...localA,
        local: { ...localA.local!, dimension: 512 },
      }),
    ).toBe(true)
    expect(embeddingConfigsAffectVectors(localA, { ...localA, maxChunkChars: 500 })).toBe(true)
    expect(embeddingConfigsAffectVectors(localA, { ...localA, overlapChunkChars: 50 })).toBe(true)
  })

  it("detects cloud model and dimensionality changes", () => {
    const prev = migrateEmbeddingConfig({ ...cloudConfig })
    expect(embeddingConfigsAffectVectors(prev, { ...prev, model: "other" })).toBe(true)
    expect(
      embeddingConfigsAffectVectors(prev, { ...prev, outputDimensionality: 768 }),
    ).toBe(true)
    expect(embeddingConfigsAffectVectors(prev, { ...prev, apiKey: "rotated" })).toBe(false)
  })
})
