import { describe, it, expect } from "vitest"
import { DEFAULT_PDF_ENGINE_CONFIG, type MineruConfig } from "@/stores/wiki-store"
import {
  migratePdfEngineState,
  normalizePdfEngineConfig,
  engineRequiresModels,
  PDF_ENGINE_IDS,
  PDF_MODEL_ENGINE_IDS,
} from "./pdf-engine-config"

const legacyMineru = (overrides: Partial<MineruConfig> = {}): MineruConfig => ({
  enabled: true,
  backend: "cloud",
  token: "legacy-token",
  modelVersion: "vlm",
  ...overrides,
})

describe("pdf-engine-config — normalizePdfEngineConfig", () => {
  it("falls back to pdfium when nothing is stored", () => {
    const config = normalizePdfEngineConfig(undefined, null)
    expect(config.activeEngine).toBe("pdfium")
    expect(config.modelSource).toBe("cn-mirror")
    expect(config.pdfmux.quality).toBe("standard")
    expect(config.paddleocr.language).toBe("ch")
  })

  it("keeps a stored engine and its options", () => {
    const config = normalizePdfEngineConfig({
      activeEngine: "docling",
      modelSource: "official",
      docling: { endpoint: "http://127.0.0.1:5001" },
      marker: { endpoint: "" },
      paddleocr: { language: "en" },
      pdfmux: { quality: "high" },
      mineru: legacyMineru(),
    })
    expect(config.activeEngine).toBe("docling")
    expect(config.modelSource).toBe("official")
    expect(config.docling.endpoint).toBe("http://127.0.0.1:5001")
    expect(config.paddleocr.language).toBe("en")
    expect(config.pdfmux.quality).toBe("high")
  })

  it("rejects an unknown engine id", () => {
    const config = normalizePdfEngineConfig({ activeEngine: "nope" }, null)
    expect(PDF_ENGINE_IDS).not.toContain("nope")
    expect(config.activeEngine).toBe("pdfium")
  })

  it("normalises an unknown model source to the mirror", () => {
    const config = normalizePdfEngineConfig({ modelSource: "whatever" }, null)
    expect(config.modelSource).toBe("cn-mirror")
  })

  it("normalises an unknown pdfmux quality to standard", () => {
    const config = normalizePdfEngineConfig({ pdfmux: { quality: "insane" } }, null)
    expect(config.pdfmux.quality).toBe("standard")
  })

  it("trims the remote endpoints", () => {
    const config = normalizePdfEngineConfig({
      docling: { endpoint: "  http://a:1  " },
      marker: { endpoint: "  " },
    }, null)
    expect(config.docling.endpoint).toBe("http://a:1")
    expect(config.marker.endpoint).toBe("")
  })
})

describe("pdf-engine-config — migratePdfEngineState", () => {
  it("selects mineru for a legacy install that had MinerU enabled", () => {
    const migrated = migratePdfEngineState({ mineruConfig: legacyMineru() })
    expect(migrated.pdfEngineConfig.activeEngine).toBe("mineru")
    expect(migrated.pdfEngineConfig.mineru.token).toBe("legacy-token")
  })

  it("selects pdfium for a legacy install without MinerU", () => {
    const migrated = migratePdfEngineState({
      mineruConfig: legacyMineru({ enabled: false }),
    })
    expect(migrated.pdfEngineConfig.activeEngine).toBe("pdfium")
  })

  it("keeps the legacy MinerU config on disk for write compatibility", () => {
    const migrated = migratePdfEngineState({ mineruConfig: legacyMineru() })
    expect(migrated.mineruConfig.token).toBe("legacy-token")
    expect(migrated.mineruConfig.enabled).toBe(true)
  })

  it("does not let a legacy config override a stored engine", () => {
    const migrated = migratePdfEngineState({
      pdfEngineConfig: { activeEngine: "pymupdf" },
      mineruConfig: legacyMineru(),
    })
    expect(migrated.pdfEngineConfig.activeEngine).toBe("pymupdf")
  })

  it("keeps the MinerU settings of a stored engine config", () => {
    const migrated = migratePdfEngineState({
      pdfEngineConfig: {
        activeEngine: "mineru",
        mineru: legacyMineru({ token: "new-token" }),
      },
    })
    expect(migrated.pdfEngineConfig.mineru.token).toBe("new-token")
  })
})

describe("pdf-engine-config — engine metadata", () => {
  it("knows which engines need models", () => {
    for (const engine of PDF_MODEL_ENGINE_IDS) {
      expect(engineRequiresModels(engine)).toBe(true)
    }
    expect(engineRequiresModels("pdfium")).toBe(false)
    expect(engineRequiresModels("pymupdf")).toBe(false)
    expect(engineRequiresModels("mineru")).toBe(false)
  })

  it("defaults to pdfium", () => {
    expect(DEFAULT_PDF_ENGINE_CONFIG.activeEngine).toBe("pdfium")
  })
})
