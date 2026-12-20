import { beforeEach, describe, expect, it, vi } from "vitest"

const mocks = vi.hoisted(() => ({
  loadLlmConfig: vi.fn(),
  saveLlmConfig: vi.fn(),
  loadProviderConfigs: vi.fn(),
  saveProviderConfigs: vi.fn(),
  loadActivePresetId: vi.fn(),
  saveActivePresetId: vi.fn(),
  loadCustomLlmPresets: vi.fn(),
  saveCustomLlmPresets: vi.fn(),
  loadTaskModelRouting: vi.fn(),
  saveTaskModelRouting: vi.fn(),
  loadProjectLlmOverrides: vi.fn(),
  saveProjectLlmOverrides: vi.fn(),
  loadSearchApiConfig: vi.fn(),
  saveSearchApiConfig: vi.fn(),
  loadEmbeddingConfig: vi.fn(),
  saveEmbeddingConfig: vi.fn(),
  loadMultimodalConfig: vi.fn(),
  saveMultimodalConfig: vi.fn(),
  loadMineruConfig: vi.fn(),
  saveMineruConfig: vi.fn(),
  loadPdfEngineConfig: vi.fn(),
  savePdfEngineConfig: vi.fn(),
  loadProxyConfig: vi.fn(),
  saveProxyConfig: vi.fn(),
  loadApiConfig: vi.fn(),
  saveApiConfig: vi.fn(),
  loadGeneralConfig: vi.fn(),
  saveGeneralConfig: vi.fn(),
  loadOutputLanguage: vi.fn(),
  saveOutputLanguage: vi.fn(),
}))

vi.mock("@/lib/project-store", () => mocks)

import {
  CONFIG_EXPORT_KEYS,
  applyImportedConfig,
  buildConfigExportPayload,
  collectExportableConfig,
  configExportFileName,
  describeConfigGroups,
  parseConfigFile,
} from "./config-transfer"

beforeEach(() => {
  for (const fn of Object.values(mocks)) fn.mockReset()
  mocks.loadLlmConfig.mockResolvedValue({ provider: "openai", apiKey: "sk-live" })
  mocks.loadProviderConfigs.mockResolvedValue({ openai: { apiKey: "sk-live" } })
  mocks.loadActivePresetId.mockResolvedValue("openai")
  mocks.loadCustomLlmPresets.mockResolvedValue([{ id: "custom-1", label: "Mine" }])
  mocks.loadTaskModelRouting.mockResolvedValue({ chatPresetId: null, ingestPresetId: "openai" })
  mocks.loadProjectLlmOverrides.mockResolvedValue({ p1: { enabled: true, presetId: "openai", model: "" } })
  mocks.loadSearchApiConfig.mockResolvedValue({ provider: "tavily", apiKey: "" })
  mocks.loadEmbeddingConfig.mockResolvedValue({ enabled: false, endpoint: "", apiKey: "", model: "" })
  mocks.loadMultimodalConfig.mockResolvedValue({ enabled: false })
  mocks.loadMineruConfig.mockResolvedValue({ enabled: false, token: "", modelVersion: "vlm" })
  mocks.loadPdfEngineConfig.mockResolvedValue({ activeEngine: "pdfium" })
  mocks.loadProxyConfig.mockResolvedValue({ enabled: false, url: "", bypassLocal: true })
  mocks.loadApiConfig.mockResolvedValue({ enabled: true, token: "tok" })
  mocks.loadGeneralConfig.mockResolvedValue({ autostart: false, closeBehavior: "minimize", parsingConcurrency: 2, ingestConcurrency: 1 })
  mocks.loadOutputLanguage.mockResolvedValue("Chinese")
  for (const fn of [
    mocks.saveLlmConfig, mocks.saveProviderConfigs, mocks.saveActivePresetId,
    mocks.saveCustomLlmPresets, mocks.saveTaskModelRouting, mocks.saveProjectLlmOverrides,
    mocks.saveSearchApiConfig, mocks.saveEmbeddingConfig, mocks.saveMultimodalConfig,
    mocks.saveMineruConfig, mocks.savePdfEngineConfig, mocks.saveProxyConfig,
    mocks.saveApiConfig, mocks.saveGeneralConfig, mocks.saveOutputLanguage,
  ]) {
    fn.mockResolvedValue(undefined)
  }
})

describe("collectExportableConfig", () => {
  it("collects exactly the 15 whitelisted keys and never project bookkeeping", async () => {
    const config = await collectExportableConfig()
    expect(Object.keys(config).sort()).toEqual([...CONFIG_EXPORT_KEYS].sort())
    expect(Object.keys(config)).toHaveLength(15)
    expect(config).not.toHaveProperty("recentProjects")
    expect(config).not.toHaveProperty("lastProject")
    expect(config).not.toHaveProperty("globalLlmConfig")
    expect(config.llmConfig).toEqual({ provider: "openai", apiKey: "sk-live" })
  })

  it("omits unset optional values but keeps activePresetId: null", async () => {
    mocks.loadLlmConfig.mockResolvedValue(null)
    mocks.loadActivePresetId.mockResolvedValue(null)
    const config = await collectExportableConfig()
    expect(config).not.toHaveProperty("llmConfig")
    expect(config).toHaveProperty("activePresetId", null)
  })
})

describe("buildConfigExportPayload", () => {
  it("wraps config with schema version, timestamp and app version", () => {
    const config = { llmConfig: { provider: "openai", apiKey: "sk-live" } }
    const payload = buildConfigExportPayload(config, {
      exportedAt: new Date("2026-12-20T09:40:00.000Z"),
      appVersion: "1.2.3",
    })
    expect(payload).toEqual({
      schemaVersion: 1,
      exportedAt: "2026-12-20T09:40:00.000Z",
      appVersion: "1.2.3",
      config,
    })
  })
})

describe("configExportFileName", () => {
  it("formats llm-wiki-config-YYYYMMDD-HHmmss.json", () => {
    const date = new Date(2026, 11, 20, 9, 5, 7)
    expect(configExportFileName(date)).toBe("llm-wiki-config-20261220-090507.json")
  })
})

describe("parseConfigFile", () => {
  const validFile = JSON.stringify({
    schemaVersion: 1,
    exportedAt: "2026-12-20T09:40:00.000Z",
    appVersion: "0.6.13",
    config: {
      llmConfig: { provider: "openai", apiKey: "sk-new" },
      outputLanguage: "English",
      recentProjects: [{ path: "/ignored" }],
      unknownKey: 123,
    },
  })

  it("accepts a valid v1 file and keeps only whitelisted keys", () => {
    const result = parseConfigFile(validFile)
    expect(result.ok).toBe(true)
    expect(Object.keys(result.config ?? {}).sort()).toEqual(["llmConfig", "outputLanguage"])
    expect(result.config).not.toHaveProperty("recentProjects")
    expect(result.config).not.toHaveProperty("unknownKey")
  })

  it("rejects invalid JSON", () => {
    expect(parseConfigFile("{")).toEqual({ ok: false, error: "invalid-json" })
  })

  it("rejects missing or unsupported schemaVersion", () => {
    expect(parseConfigFile(JSON.stringify({ config: {} })).error).toBe("unsupported-version")
    expect(parseConfigFile(JSON.stringify({ schemaVersion: 2, config: {} })).error).toBe("unsupported-version")
  })

  it("rejects non-object config", () => {
    expect(parseConfigFile("[]").error).toBe("invalid-config")
    expect(parseConfigFile("null").error).toBe("invalid-config")
    expect(parseConfigFile(JSON.stringify({ schemaVersion: 1, config: [] })).error).toBe("invalid-config")
    expect(parseConfigFile(JSON.stringify({ schemaVersion: 1, config: "nope" })).error).toBe("invalid-config")
    expect(parseConfigFile(JSON.stringify({ schemaVersion: 1 })).error).toBe("invalid-config")
  })

  it("rejects values with the wrong structural type and reports the key", () => {
    const bad = parseConfigFile(JSON.stringify({
      schemaVersion: 1,
      config: { llmConfig: [], outputLanguage: 42 },
    }))
    expect(bad.ok).toBe(false)
    expect(bad.error).toBe("invalid-config")
    expect(["llmConfig", "outputLanguage"]).toContain(bad.key)
  })

  it("validates each whitelisted key's shape", () => {
    const valid = parseConfigFile(JSON.stringify({
      schemaVersion: 1,
      config: {
        providerConfigs: {},
        activePresetId: null,
        customLlmPresets: [{ id: "custom-1", label: "Mine" }],
        projectLlmOverrides: {},
        outputLanguage: "Chinese",
      },
    }))
    expect(valid.ok).toBe(true)

    for (const [key, value] of [
      ["providerConfigs", []],
      ["customLlmPresets", {}],
      ["activePresetId", 7],
      ["outputLanguage", ""],
      ["projectLlmOverrides", null],
    ] as const) {
      const result = parseConfigFile(JSON.stringify({ schemaVersion: 1, config: { [key]: value } }))
      expect(result.ok, `${key}`).toBe(false)
      expect(result.key, `${key}`).toBe(key)
    }
  })

  it("rejects a file with no recognised config keys", () => {
    expect(parseConfigFile(JSON.stringify({ schemaVersion: 1, config: { foo: 1 } }))).toEqual({
      ok: false,
      error: "no-config-keys",
    })
  })
})

describe("applyImportedConfig", () => {
  it("writes present keys and leaves absent keys untouched", async () => {
    const result = await applyImportedConfig({
      llmConfig: { provider: "openai", apiKey: "sk-new" },
      outputLanguage: "English",
    })
    expect(result).toEqual({ applied: ["llmConfig", "outputLanguage"], failed: [] })
    expect(mocks.saveLlmConfig).toHaveBeenCalledWith({ provider: "openai", apiKey: "sk-new" })
    expect(mocks.saveOutputLanguage).toHaveBeenCalledWith("English")
    expect(mocks.saveProviderConfigs).not.toHaveBeenCalled()
    expect(mocks.saveApiConfig).not.toHaveBeenCalled()
  })

  it("collects per-key failures without aborting the remaining keys", async () => {
    mocks.saveLlmConfig.mockRejectedValueOnce(new Error("disk full"))
    const result = await applyImportedConfig({
      llmConfig: { provider: "openai" },
      proxyConfig: { enabled: false, url: "", bypassLocal: true },
    })
    expect(result.applied).toEqual(["proxyConfig"])
    expect(result.failed).toEqual([{ key: "llmConfig", error: "disk full" }])
    expect(mocks.saveProxyConfig).toHaveBeenCalled()
  })

  it("saves pdfEngineConfig first and skips the redundant mineruConfig mirror write", async () => {
    const callOrder: string[] = []
    mocks.savePdfEngineConfig.mockImplementation(async () => {
      callOrder.push("pdfEngineConfig")
    })
    mocks.saveMineruConfig.mockImplementation(async () => {
      callOrder.push("mineruConfig")
    })
    const result = await applyImportedConfig({
      mineruConfig: { enabled: true, token: "t", modelVersion: "vlm" },
      pdfEngineConfig: { activeEngine: "mineru" },
    })
    // savePdfEngineConfig rewrites the mineru mirror itself, so the separate
    // MinerU write would clobber the just-imported settings.
    expect(result.applied).toEqual(["pdfEngineConfig"])
    expect(callOrder).toEqual(["pdfEngineConfig"])
    expect(mocks.savePdfEngineConfig).toHaveBeenCalledWith({ activeEngine: "mineru" })
    expect(mocks.saveMineruConfig).not.toHaveBeenCalled()
  })

  it("still saves mineruConfig when the engine key is absent or its save fails", async () => {
    const result = await applyImportedConfig({
      mineruConfig: { enabled: false, token: "", modelVersion: "vlm" },
    })
    expect(result.applied).toEqual(["mineruConfig"])
    expect(mocks.saveMineruConfig).toHaveBeenCalledTimes(1)

    mocks.savePdfEngineConfig.mockRejectedValueOnce(new Error("disk full"))
    const failed = await applyImportedConfig({
      mineruConfig: { enabled: false, token: "", modelVersion: "vlm" },
      pdfEngineConfig: { activeEngine: "pdfium" },
    })
    expect(failed.applied).toEqual(["mineruConfig"])
    expect(failed.failed).toEqual([{ key: "pdfEngineConfig", error: "disk full" }])
  })
})

describe("describeConfigGroups", () => {
  it("groups present keys in display order with counts", () => {
    expect(describeConfigGroups(["apiConfig", "llmConfig", "proxyConfig", "searchApiConfig"])).toEqual([
      { group: "llm", keys: ["llmConfig"] },
      { group: "retrieval", keys: ["searchApiConfig"] },
      { group: "network", keys: ["proxyConfig", "apiConfig"] },
    ])
  })
})
