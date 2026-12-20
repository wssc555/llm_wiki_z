/**
 * Application configuration export / import (design doc 需求一).
 *
 * Only the whitelisted app-state.json keys below travel in the export file —
 * project-scoped or machine-local bookkeeping (`recentProjects`, `lastProject`,
 * `language`, `theme`, zoom, update check, …) is deliberately excluded.
 *
 * Merge semantics are key-level replacement: a key present in the imported
 * file replaces the current value wholesale; a key absent from the file is
 * left untouched. No field-level deep merge is performed — exports are full
 * snapshots, and merging would resurrect deleted providers or presets.
 *
 * The exported JSON intentionally contains plaintext API keys so a full
 * backup can restore working credentials; callers must confirm with the user
 * and warn about handling.
 */
import type { OutputLanguage } from "@/lib/output-language-options"
import type {
  ApiConfig,
  CustomLlmPreset,
  EmbeddingConfig,
  GeneralConfig,
  LlmConfig,
  MineruConfig,
  MultimodalConfig,
  PdfEngineConfig,
  ProjectLlmOverride,
  ProviderConfigs,
  ProxyConfig,
  SearchApiConfig,
  TaskModelRoutingConfig,
} from "@/stores/wiki-store"
import {
  loadActivePresetId,
  loadApiConfig,
  loadCustomLlmPresets,
  loadEmbeddingConfig,
  loadGeneralConfig,
  loadLlmConfig,
  loadMineruConfig,
  loadMultimodalConfig,
  loadOutputLanguage,
  loadPdfEngineConfig,
  loadProjectLlmOverrides,
  loadProviderConfigs,
  loadProxyConfig,
  loadSearchApiConfig,
  loadTaskModelRouting,
  saveActivePresetId,
  saveApiConfig,
  saveCustomLlmPresets,
  saveEmbeddingConfig,
  saveGeneralConfig,
  saveLlmConfig,
  saveMineruConfig,
  saveMultimodalConfig,
  saveOutputLanguage,
  savePdfEngineConfig,
  saveProjectLlmOverrides,
  saveProviderConfigs,
  saveProxyConfig,
  saveSearchApiConfig,
  saveTaskModelRouting,
} from "@/lib/project-store"

export const CONFIG_EXPORT_SCHEMA_VERSION = 1

/**
 * Whitelist of app-state.json keys included in an export.
 *
 * `globalLlmConfig` is intentionally absent: it is an in-memory mirror of
 * `llmConfig` (hydrated from the same key on boot), not a separate persisted
 * key, so exporting it would duplicate data and importing it would be a no-op.
 */
export const CONFIG_EXPORT_KEYS = [
  // LLM
  "llmConfig",
  "providerConfigs",
  "activePresetId",
  "customLlmPresets",
  "taskModelRouting",
  "projectLlmOverrides",
  // Retrieval / embeddings
  "searchApiConfig",
  "embeddingConfig",
  // Parsing
  "multimodalConfig",
  "mineruConfig",
  "pdfEngineConfig",
  // Network / services
  "proxyConfig",
  "apiConfig",
  // General
  "generalConfig",
  "outputLanguage",
] as const

export type ConfigExportKey = (typeof CONFIG_EXPORT_KEYS)[number]

export type ConfigGroupId = "llm" | "retrieval" | "parsing" | "network" | "general"

export const CONFIG_GROUP_ORDER: readonly ConfigGroupId[] = [
  "llm",
  "retrieval",
  "parsing",
  "network",
  "general",
]

export const CONFIG_KEY_GROUPS: Record<ConfigGroupId, readonly ConfigExportKey[]> = {
  llm: [
    "llmConfig",
    "providerConfigs",
    "activePresetId",
    "customLlmPresets",
    "taskModelRouting",
    "projectLlmOverrides",
  ],
  retrieval: ["searchApiConfig", "embeddingConfig"],
  parsing: ["multimodalConfig", "mineruConfig", "pdfEngineConfig"],
  network: ["proxyConfig", "apiConfig"],
  general: ["generalConfig", "outputLanguage"],
}

export interface ConfigExportPayload {
  schemaVersion: number
  exportedAt: string
  appVersion: string
  config: Partial<Record<ConfigExportKey, unknown>>
}

export type ConfigImportErrorCode =
  | "invalid-json"
  | "unsupported-version"
  | "invalid-config"
  | "no-config-keys"

export interface ParseConfigFileResult {
  ok: boolean
  config?: Partial<Record<ConfigExportKey, unknown>>
  error?: ConfigImportErrorCode
  /** Offending key when `error === "invalid-config"`. */
  key?: ConfigExportKey
}

export interface ApplyImportedConfigResult {
  applied: ConfigExportKey[]
  failed: Array<{ key: ConfigExportKey; error: string }>
}

const CONFIG_LOADERS: Record<ConfigExportKey, () => Promise<unknown>> = {
  llmConfig: () => loadLlmConfig(),
  providerConfigs: () => loadProviderConfigs(),
  activePresetId: () => loadActivePresetId(),
  customLlmPresets: () => loadCustomLlmPresets(),
  taskModelRouting: () => loadTaskModelRouting(),
  projectLlmOverrides: () => loadProjectLlmOverrides(),
  searchApiConfig: () => loadSearchApiConfig(),
  embeddingConfig: () => loadEmbeddingConfig(),
  multimodalConfig: () => loadMultimodalConfig(),
  mineruConfig: () => loadMineruConfig(),
  pdfEngineConfig: () => loadPdfEngineConfig(),
  proxyConfig: () => loadProxyConfig(),
  apiConfig: () => loadApiConfig(),
  generalConfig: () => loadGeneralConfig(),
  outputLanguage: () => loadOutputLanguage(),
}

const CONFIG_SAVERS: Record<ConfigExportKey, (value: unknown) => Promise<void>> = {
  llmConfig: (value) => saveLlmConfig(value as LlmConfig),
  providerConfigs: (value) => saveProviderConfigs(value as ProviderConfigs),
  activePresetId: (value) => saveActivePresetId(value as string | null),
  customLlmPresets: (value) => saveCustomLlmPresets(value as CustomLlmPreset[]),
  taskModelRouting: (value) => saveTaskModelRouting(value as TaskModelRoutingConfig),
  projectLlmOverrides: (value) => saveProjectLlmOverrides(value as Record<string, ProjectLlmOverride>),
  searchApiConfig: (value) => saveSearchApiConfig(value as SearchApiConfig),
  embeddingConfig: (value) => saveEmbeddingConfig(value as EmbeddingConfig),
  multimodalConfig: (value) => saveMultimodalConfig(value as MultimodalConfig),
  mineruConfig: (value) => saveMineruConfig(value as MineruConfig),
  pdfEngineConfig: (value) => savePdfEngineConfig(value as PdfEngineConfig),
  proxyConfig: (value) => saveProxyConfig(value as ProxyConfig),
  apiConfig: (value) => saveApiConfig(value as ApiConfig),
  generalConfig: (value) => saveGeneralConfig(value as GeneralConfig),
  outputLanguage: (value) => saveOutputLanguage(value as OutputLanguage),
}

function isPlainObject(value: unknown): value is Record<string, unknown> {
  return value !== null && typeof value === "object" && !Array.isArray(value)
}

/**
 * Lightweight structural guard per key. Existing normalizers in
 * project-store.ts handle field-level coercion; this only rejects values of
 * the wrong shape before anything is written.
 */
function isValidConfigValue(key: ConfigExportKey, value: unknown): boolean {
  switch (key) {
    case "activePresetId":
      return value === null || typeof value === "string"
    case "customLlmPresets":
      return Array.isArray(value) && value.every((entry) => isPlainObject(entry))
    case "outputLanguage":
      return typeof value === "string" && value.trim().length > 0
    default:
      return isPlainObject(value)
  }
}

/** Read the latest persisted values for every whitelisted key in parallel. */
export async function collectExportableConfig(): Promise<Partial<Record<ConfigExportKey, unknown>>> {
  const entries = await Promise.all(
    CONFIG_EXPORT_KEYS.map(async (key) => [key, await CONFIG_LOADERS[key]()] as const),
  )
  const config: Partial<Record<ConfigExportKey, unknown>> = {}
  for (const [key, value] of entries) {
    if (value === undefined) continue
    // `activePresetId: null` is meaningful ("no active preset"); other nulls
    // mean "never persisted" and are omitted so importing cannot wipe them.
    if (value === null && key !== "activePresetId") continue
    config[key] = value
  }
  return config
}

export function buildConfigExportPayload(
  config: Partial<Record<ConfigExportKey, unknown>>,
  options: { exportedAt?: Date; appVersion?: string } = {},
): ConfigExportPayload {
  const appVersion =
    options.appVersion ??
    (typeof __APP_VERSION__ !== "undefined" ? __APP_VERSION__ : "unknown")
  return {
    schemaVersion: CONFIG_EXPORT_SCHEMA_VERSION,
    exportedAt: (options.exportedAt ?? new Date()).toISOString(),
    appVersion,
    config,
  }
}

/** `llm-wiki-config-YYYYMMDD-HHmmss.json` in local time. */
export function configExportFileName(date: Date = new Date()): string {
  const pad = (value: number) => String(value).padStart(2, "0")
  const stamp =
    `${date.getFullYear()}${pad(date.getMonth() + 1)}${pad(date.getDate())}` +
    `-${pad(date.getHours())}${pad(date.getMinutes())}${pad(date.getSeconds())}`
  return `llm-wiki-config-${stamp}.json`
}

/** Trigger a browser download for the payload and return the file name. */
export function triggerConfigDownload(payload: ConfigExportPayload, date: Date = new Date()): string {
  const fileName = configExportFileName(date)
  const blob = new Blob([JSON.stringify(payload, null, 2)], { type: "application/json" })
  const url = URL.createObjectURL(blob)
  const anchor = document.createElement("a")
  anchor.href = url
  anchor.download = fileName
  anchor.style.display = "none"
  document.body.appendChild(anchor)
  anchor.click()
  anchor.remove()
  setTimeout(() => URL.revokeObjectURL(url), 0)
  return fileName
}

/**
 * Parse and validate an exported config file. Everything is checked up front
 * so a malformed file can never leave a half-applied state.
 */
export function parseConfigFile(raw: string): ParseConfigFileResult {
  let parsed: unknown
  try {
    parsed = JSON.parse(raw)
  } catch {
    return { ok: false, error: "invalid-json" }
  }
  if (!isPlainObject(parsed)) return { ok: false, error: "invalid-config" }
  if (parsed.schemaVersion !== CONFIG_EXPORT_SCHEMA_VERSION) {
    return { ok: false, error: "unsupported-version" }
  }
  const rawConfig = parsed.config
  if (!isPlainObject(rawConfig)) return { ok: false, error: "invalid-config" }

  const config: Partial<Record<ConfigExportKey, unknown>> = {}
  for (const key of CONFIG_EXPORT_KEYS) {
    if (!Object.prototype.hasOwnProperty.call(rawConfig, key)) continue
    const value = rawConfig[key]
    if (value === undefined) continue
    if (!isValidConfigValue(key, value)) return { ok: false, error: "invalid-config", key }
    config[key] = value
  }
  if (Object.keys(config).length === 0) return { ok: false, error: "no-config-keys" }
  return { ok: true, config }
}

/**
 * Write each whitelisted key independently. A failure on one key does not
 * abort the others; callers get the per-key failure list for reporting.
 *
 * `savePdfEngineConfig` also rewrites the legacy `mineruConfig` mirror from
 * its own normalized value, and load-time migration gives the engine key
 * precedence over the mirror, so the engine key is saved before — and, when
 * both keys are present, instead of — `mineruConfig`. Otherwise the engine
 * save would clobber the freshly imported MinerU settings.
 */
export async function applyImportedConfig(
  config: Partial<Record<ConfigExportKey, unknown>>,
): Promise<ApplyImportedConfigResult> {
  const applied: ConfigExportKey[] = []
  const failed: Array<{ key: ConfigExportKey; error: string }> = []
  const present = CONFIG_EXPORT_KEYS.filter(
    (key) => Object.prototype.hasOwnProperty.call(config, key) && config[key] !== undefined,
  )
  // `mineruConfig` must come after `pdfEngineConfig`; every other key keeps
  // its whitelist order.
  const order: ConfigExportKey[] = present.filter((key) => key !== "mineruConfig")
  if (present.includes("mineruConfig")) order.push("mineruConfig")
  for (const key of order) {
    if (key === "mineruConfig" && applied.includes("pdfEngineConfig")) continue
    try {
      await CONFIG_SAVERS[key](config[key])
      applied.push(key)
    } catch (error) {
      failed.push({ key, error: error instanceof Error ? error.message : String(error) })
    }
  }
  return { applied, failed }
}

/** Group keys present in an export for the import confirmation summary. */
export function describeConfigGroups(
  keys: readonly string[],
): Array<{ group: ConfigGroupId; keys: ConfigExportKey[] }> {
  const present = new Set(keys)
  const groups: Array<{ group: ConfigGroupId; keys: ConfigExportKey[] }> = []
  for (const group of CONFIG_GROUP_ORDER) {
    const groupKeys = CONFIG_KEY_GROUPS[group].filter((key) => present.has(key))
    if (groupKeys.length > 0) groups.push({ group, keys: groupKeys })
  }
  return groups
}
