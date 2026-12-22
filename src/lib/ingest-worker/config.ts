import type { LlmConfig, ProjectLlmOverride, WikiState } from "@/stores/wiki-store"
import type { WikiProject } from "@/types/wiki"
import { resolveProjectLlmConfig, resolveTaskLlmConfig } from "@/lib/llm-task-routing"
import { normalizeSourceWatchConfig } from "@/lib/source-watch-config"
import { migrateEmbeddingConfig } from "@/lib/embedding-config"
import { migratePdfEngineState } from "@/lib/pdf-engine-config"

export type PersistedState = Record<string, unknown>

const DEFAULT_LLM: LlmConfig = {
  provider: "openai", apiKey: "", model: "", ollamaUrl: "http://localhost:11434",
  customEndpoint: "", maxContextSize: 204800, reasoning: { mode: "auto" },
}

/** Resolve the same persisted project/provider routing the browser uses. */
export function projectRuntimeState(saved: PersistedState, project: WikiProject): WikiState {
  const globalConfig = { ...DEFAULT_LLM, ...saved.llmConfig as Partial<LlmConfig> }
  const overrides = (saved.projectLlmOverrides ?? {}) as Record<string, ProjectLlmOverride>
  const projectOverride = overrides[project.id] ?? { enabled: false, presetId: null, model: "" }
  const providers = (saved.providerConfigs ?? {}) as WikiState["providerConfigs"]
  const customPresets = (saved.customLlmPresets ?? []) as WikiState["customLlmPresets"]
  const routing = (saved.taskModelRouting ?? { chatPresetId: null, ingestPresetId: null }) as WikiState["taskModelRouting"]
  const base = resolveProjectLlmConfig(globalConfig, providers, projectOverride, customPresets)
  const llmConfig = resolveTaskLlmConfig("ingest", base, providers, routing, projectOverride, customPresets)
  const languages = (saved.projectOutputLanguages ?? {}) as Record<string, WikiState["outputLanguage"]>
  const pdf = migratePdfEngineState({ pdfEngineConfig: saved.pdfEngineConfig, mineruConfig: saved.mineruConfig })
  return {
    ...saved, project, llmConfig, globalLlmConfig: globalConfig,
    projectLlmOverride: projectOverride, providerConfigs: providers, taskModelRouting: routing,
    customLlmPresets: customPresets,
    outputLanguage: languages[project.id] ?? saved.outputLanguage ?? "auto",
    sourceWatchConfig: normalizeSourceWatchConfig(saved.sourceWatchConfig as Partial<WikiState["sourceWatchConfig"]>),
    pdfEngineConfig: pdf.pdfEngineConfig,
    mineruConfig: pdf.pdfEngineConfig.mineru,
    embeddingConfig: migrateEmbeddingConfig(saved.embeddingConfig as WikiState["embeddingConfig"]),
    multimodalConfig: { enabled: false, useMainLlm: true, concurrency: 4, ...saved.multimodalConfig as object },
    fileTree: [],
    bumpDataVersion() {},
    setFileTree() {},
  } as unknown as WikiState
}
