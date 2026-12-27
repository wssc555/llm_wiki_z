import { describe, expect, it } from "vitest"
import { __projectStoreTest } from "./project-store"

describe("project-store MinerU config normalization", () => {
  it("preserves valid MinerU config values", () => {
    expect(__projectStoreTest.normalizeMineruConfig({
      enabled: true,
      backend: "local",
      localEndpoint: "http://localhost:9000/mineru",
      localToken: " local-secret ",
      localBackend: "pipeline",
      localEffort: "high",
      localParseMethod: "ocr",
      localLanguage: "korean",
      localFormulaEnabled: false,
      localTableEnabled: true,
      localImageAnalysis: false,
      localServerUrl: "http://localhost:30000",
      token: "token-123",
      modelVersion: "pipeline",
    })).toEqual({
      enabled: true,
      backend: "local",
      localEndpoint: "http://localhost:9000/mineru",
      localToken: "local-secret",
      localBackend: "pipeline",
      localEffort: "high",
      localParseMethod: "ocr",
      localLanguage: "korean",
      localFormulaEnabled: false,
      localTableEnabled: true,
      localImageAnalysis: false,
      localServerUrl: "http://localhost:30000",
      token: "token-123",
      modelVersion: "pipeline",
    })
  })

  it("migrates legacy and malformed MinerU config values to safe defaults", () => {
    expect(__projectStoreTest.normalizeMineruConfig({
      enabled: "yes" as unknown as boolean,
      token: 123 as unknown as string,
      modelVersion: "mineru-html" as "vlm",
    })).toEqual({
      enabled: false,
      backend: "cloud",
      localEndpoint: "http://127.0.0.1:8000",
      localToken: "",
      localBackend: "hybrid-engine",
      localEffort: "medium",
      localParseMethod: "auto",
      localLanguage: "ch",
      localFormulaEnabled: true,
      localTableEnabled: true,
      localImageAnalysis: true,
      localServerUrl: "",
      token: "",
      modelVersion: "vlm",
    })
  })
})

describe("project-store zoom normalization", () => {
  it("preserves valid zoom values", () => {
    expect(__projectStoreTest.normalizeZoomLevel(0.5)).toBe(0.5)
    expect(__projectStoreTest.normalizeZoomLevel(1.25)).toBe(1.25)
    expect(__projectStoreTest.normalizeZoomLevel(3)).toBe(3)
  })

  it("clamps finite out-of-range values", () => {
    expect(__projectStoreTest.normalizeZoomLevel(-2)).toBe(0.5)
    expect(__projectStoreTest.normalizeZoomLevel(0)).toBe(0.5)
    expect(__projectStoreTest.normalizeZoomLevel(0.49)).toBe(0.5)
    expect(__projectStoreTest.normalizeZoomLevel(3.01)).toBe(3)
  })

  it("falls back to 100% for malformed values", () => {
    expect(__projectStoreTest.normalizeZoomLevel(undefined)).toBe(1)
    expect(__projectStoreTest.normalizeZoomLevel(null)).toBe(1)
    expect(__projectStoreTest.normalizeZoomLevel(Number.NaN)).toBe(1)
    expect(__projectStoreTest.normalizeZoomLevel(Number.POSITIVE_INFINITY)).toBe(1)
    expect(__projectStoreTest.normalizeZoomLevel("150")).toBe(1)
  })
})

describe("project-store custom LLM preset normalization", () => {
  it("keeps valid unique presets and bounds labels", () => {
    const longLabel = "x".repeat(100)
    expect(__projectStoreTest.normalizeCustomLlmPresets([
      { id: "custom-one", label: " Team Gateway " },
      { id: "custom-one", label: "duplicate" },
      { id: "custom-two", label: longLabel },
      { id: "openai", label: "collision" },
      { id: "custom-empty", label: " " },
    ])).toEqual([
      { id: "custom-one", label: "Team Gateway" },
      { id: "custom-two", label: "x".repeat(80) },
    ])
  })
})

describe("project-store general config normalization", () => {
  it("defaults the concurrency knobs to 2 / 1 / 3", () => {
    const normalized = __projectStoreTest.normalizeGeneralConfig({})
    expect(normalized.parsingConcurrency).toBe(2)
    expect(normalized.ingestConcurrency).toBe(1)
    expect(normalized.reviewRebuildConcurrency).toBe(3)
  })

  it("clamps out-of-range values and falls back on garbage", () => {
    expect(__projectStoreTest.normalizeGeneralConfig({ parsingConcurrency: 100 }).parsingConcurrency).toBe(64)
    expect(__projectStoreTest.normalizeGeneralConfig({ ingestConcurrency: 0 }).ingestConcurrency).toBe(1)
    expect(
      __projectStoreTest.normalizeGeneralConfig({ parsingConcurrency: Number.NaN }).parsingConcurrency,
    ).toBe(2)
    expect(
      __projectStoreTest.normalizeGeneralConfig({ ingestConcurrency: Number.NaN }).ingestConcurrency,
    ).toBe(1)
    expect(__projectStoreTest.normalizeGeneralConfig({ reviewRebuildConcurrency: 99 }).reviewRebuildConcurrency).toBe(8)
    expect(__projectStoreTest.normalizeGeneralConfig({ reviewRebuildConcurrency: 0 }).reviewRebuildConcurrency).toBe(1)
    expect(
      __projectStoreTest.normalizeGeneralConfig({ reviewRebuildConcurrency: Number.NaN }).reviewRebuildConcurrency,
    ).toBe(3)
  })

  it("keeps the concurrency fields through the whitelist projection", () => {
    // The normalizer rebuilds the object field by field; a missing entry here
    // would silently erase the user's setting on every save.
    const normalized = __projectStoreTest.normalizeGeneralConfig({
      autostart: true,
      closeBehavior: "exit",
      parsingConcurrency: 6,
      ingestConcurrency: 3,
      reviewRebuildConcurrency: 5,
    })
    expect(normalized).toEqual({
      autostart: true,
      closeBehavior: "exit",
      parsingConcurrency: 6,
      ingestConcurrency: 3,
      reviewRebuildConcurrency: 5,
    })
  })
})
