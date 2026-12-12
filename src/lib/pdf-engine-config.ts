import {
  DEFAULT_PDF_ENGINE_CONFIG,
  type MineruConfig,
  type PdfEngineConfig,
  type PdfEngineId,
  type PdfModelSource,
  type PdfmuxQuality,
} from "@/stores/wiki-store"

/**
 * Normalisation + migration for the PDF engine configuration.
 *
 * The engine selector replaced the MinerU-only switch, so an existing
 * installation has a `mineruConfig` on disk but no `pdfEngineConfig`. The
 * migration rules (design doc §6.2):
 *
 * 1. No `pdfEngineConfig` but a legacy `mineruConfig` → copy the MinerU
 *    settings over and pick `mineru` as the active engine when MinerU was
 *    enabled, `pdfium` otherwise.
 * 2. The legacy `mineruConfig` key stays on disk for one release cycle so
 *    downgrading does not lose the settings.
 */

export const PDF_ENGINE_IDS: readonly PdfEngineId[] = [
  "pdfium",
  "mineru",
  "docling",
  "marker",
  "paddleocr",
  "pymupdf",
  "pdfmux",
]

/** Engines whose weights are downloaded on demand. */
export const PDF_MODEL_ENGINE_IDS: readonly PdfEngineId[] = [
  "docling",
  "marker",
  "paddleocr",
  "pdfmux",
]

const PDFMUX_QUALITIES = new Set<PdfmuxQuality>(["fast", "standard", "high"])

function isPdfEngineId(value: unknown): value is PdfEngineId {
  return typeof value === "string" && (PDF_ENGINE_IDS as readonly string[]).includes(value)
}

function normaliseEndpoint(value: unknown): string {
  return typeof value === "string" ? value.trim() : ""
}

function normaliseMineru(config: unknown): MineruConfig {
  const source = (config ?? {}) as Partial<MineruConfig>
  return {
    ...DEFAULT_PDF_ENGINE_CONFIG.mineru,
    ...source,
    enabled: source.enabled === true,
    token: typeof source.token === "string" ? source.token : "",
    modelVersion: source.modelVersion === "pipeline" ? "pipeline" : "vlm",
  }
}

/**
 * Build a valid {@link PdfEngineConfig} from whatever is on disk.
 *
 * `legacy` is the old `mineruConfig` value; it is only consulted when no
 * `pdfEngineConfig` exists yet.
 */
export function normalizePdfEngineConfig(
  raw: unknown,
  legacy?: MineruConfig | null,
): PdfEngineConfig {
  const source = (raw ?? {}) as Partial<PdfEngineConfig> & Record<string, unknown>
  const hasConfig = raw !== null && raw !== undefined && typeof raw === "object"

  // Migration rule 1: first run after the upgrade.
  let activeEngine: PdfEngineId
  if (!hasConfig || !isPdfEngineId(source.activeEngine)) {
    const legacyMineru = normaliseMineru(legacy ?? undefined)
    activeEngine = legacyMineru.enabled ? "mineru" : "pdfium"
  } else {
    activeEngine = source.activeEngine
  }

  const modelSource: PdfModelSource =
    source.modelSource === "official" ? "official" : "cn-mirror"

  const pdfmuxQuality = PDFMUX_QUALITIES.has(source.pdfmux?.quality as PdfmuxQuality)
    ? (source.pdfmux?.quality as PdfmuxQuality)
    : "standard"

  return {
    activeEngine,
    modelSource,
    mineru: normaliseMineru(source.mineru ?? legacy ?? undefined),
    docling: { endpoint: normaliseEndpoint(source.docling?.endpoint) },
    marker: { endpoint: normaliseEndpoint(source.marker?.endpoint) },
    paddleocr: {
      language:
        typeof source.paddleocr?.language === "string" && source.paddleocr.language.trim()
          ? source.paddleocr.language.trim()
          : "ch",
    },
    pdfmux: { quality: pdfmuxQuality },
  }
}

/**
 * Migrate the persisted state: returns the config to store plus the legacy
 * MinerU config that must be kept on disk for write compatibility.
 */
export function migratePdfEngineState(stored: {
  pdfEngineConfig?: unknown
  mineruConfig?: unknown
}): { pdfEngineConfig: PdfEngineConfig; mineruConfig: MineruConfig } {
  const legacy = (stored.mineruConfig ?? null) as MineruConfig | null
  const pdfEngineConfig = normalizePdfEngineConfig(stored.pdfEngineConfig, legacy)
  return {
    pdfEngineConfig,
    // Rule 2: the legacy key stays on disk for one release cycle.
    mineruConfig: pdfEngineConfig.mineru,
  }
}

/** Does this engine need model weights downloaded before it can run? */
export function engineRequiresModels(engine: PdfEngineId): boolean {
  return (PDF_MODEL_ENGINE_IDS as readonly string[]).includes(engine)
}

/** Human-readable label for an engine id — used by the settings panel. */
export const PDF_ENGINE_LABELS: Record<PdfEngineId, string> = {
  pdfium: "pdfium",
  mineru: "MinerU",
  docling: "Docling",
  marker: "Marker",
  paddleocr: "PaddleOCR",
  pymupdf: "PyMuPDF",
  pdfmux: "pdfmux",
}
