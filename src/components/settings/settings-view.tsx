import { useCallback, useEffect, useMemo, useState } from "react"
import {
  Bot,
  Binary,
  Globe,
  Languages,
  Palette,
  Info,
  Image as ImageIcon,
  Network,
  History,
  Wrench,
  Clock,
  FolderSync,
  Server,
  Settings,
  FileText,
} from "lucide-react"
import { useTranslation } from "react-i18next"
import { invoke } from "@/lib/transport"
import { disableAutostart, enableAutostart } from "@/lib/transport"
import i18n from "@/i18n"
import { Button } from "@/components/ui/button"
import { useWikiStore } from "@/stores/wiki-store"
import type { EmbeddingConfig } from "@/stores/wiki-store"
import { useChatStore } from "@/stores/chat-store"
import { useUpdateStore, hasAvailableUpdate } from "@/stores/update-store"
import { useZoomStore } from "@/stores/zoom-store"
import { clampUserConcurrency } from "@/lib/concurrency-limits"
import {
  loadSourceWatchAllProjects,
  loadSourceWatchConfig,
  saveLanguage,
  saveTheme,
  loadTheme,
} from "@/lib/project-store"
import { applyTheme, type AppTheme } from "@/lib/theme"
import type { SettingsDraft, DraftSetter } from "./settings-types"
import { normalizeSourceWatchConfig } from "@/lib/source-watch-config"
import { LlmProviderSection } from "./sections/llm-provider-section"
import { EmbeddingSection } from "./sections/embedding-section"
import { MultimodalSection } from "./sections/multimodal-section"
import { WebSearchSection } from "./sections/web-search-section"
import { OutputSection } from "./sections/output-section"
import { InterfaceSection } from "./sections/interface-section"
import { NetworkSection } from "./sections/network-section"
import { ScheduledImportSection } from "./sections/scheduled-import-section"
import { SourceWatchSection } from "./sections/source-watch-section"
import { PdfEngineSection } from "./sections/pdf-engine-section"
import { ApiServerSection } from "./sections/api-server-section"
import { GeneralSection } from "./sections/general-section"
import { ChangelogSection } from "./sections/changelog-section"
import { MaintenanceSection } from "./sections/maintenance-section"
import { AboutSection } from "./sections/about-section"
import { Dialog, DialogContent, DialogDescription, DialogFooter, DialogHeader, DialogTitle } from "@/components/ui/dialog"
import { embeddingConfigFromDraft, embeddingConfigsAffectVectors } from "@/lib/embedding-config"
import { markEmbeddingStale, clearEmbeddingStale } from "@/lib/embedding-stale"

type CategoryId =
  | "general"
  | "llm"
  | "embedding"
  | "multimodal"
  | "web-search"
  | "network"
  | "source-watch"
  | "scheduled-import"
  | "pdfEngine"
  | "api-server"
  | "output"
  | "interface"
  | "maintenance"
  | "changelog"
  | "about"

interface Category {
  id: CategoryId
  /** i18n key under settings.categories — resolved at render time so
   *  switching language in Settings → Interface takes effect without
   *  remounting this component (Bug #53). */
  labelKey: string
  icon: typeof Bot
}

const CATEGORIES: Category[] = [
  { id: "general", labelKey: "settings.categories.general", icon: Settings },
  { id: "llm", labelKey: "settings.categories.llm", icon: Bot },
  { id: "embedding", labelKey: "settings.categories.embedding", icon: Binary },
  { id: "multimodal", labelKey: "settings.categories.multimodal", icon: ImageIcon },
  { id: "web-search", labelKey: "settings.categories.webSearch", icon: Globe },
  { id: "network", labelKey: "settings.categories.network", icon: Network },
  { id: "source-watch", labelKey: "settings.categories.sourceWatch", icon: FolderSync },
  { id: "scheduled-import", labelKey: "settings.categories.scheduledImport", icon: Clock },
  { id: "pdfEngine", labelKey: "settings.categories.pdfEngine", icon: FileText },
  { id: "api-server", labelKey: "settings.categories.apiServer", icon: Server },
  { id: "output", labelKey: "settings.categories.output", icon: Languages },
  { id: "interface", labelKey: "settings.categories.interface", icon: Palette },
  { id: "maintenance", labelKey: "settings.categories.maintenance", icon: Wrench },
  { id: "changelog", labelKey: "settings.categories.changelog", icon: History },
  { id: "about", labelKey: "settings.categories.about", icon: Info },
]

function initialDraft(
  llm: ReturnType<typeof useWikiStore.getState>["llmConfig"],
  embed: ReturnType<typeof useWikiStore.getState>["embeddingConfig"],
  multimodal: ReturnType<typeof useWikiStore.getState>["multimodalConfig"],
  outputLanguage: ReturnType<typeof useWikiStore.getState>["outputLanguage"],
  proxy: ReturnType<typeof useWikiStore.getState>["proxyConfig"],
  scheduledImport: ReturnType<typeof useWikiStore.getState>["scheduledImportConfig"],
  sourceWatch: ReturnType<typeof useWikiStore.getState>["sourceWatchConfig"],
  sourceWatchAllProjects: boolean,
  mineru: ReturnType<typeof useWikiStore.getState>["mineruConfig"],
  pdfEngine: ReturnType<typeof useWikiStore.getState>["pdfEngineConfig"],
  apiConfig: ReturnType<typeof useWikiStore.getState>["apiConfig"],
  generalConfig: ReturnType<typeof useWikiStore.getState>["generalConfig"],
  maxHistoryMessages: number,
  uiLanguage: string,
  projectPath?: string,
  theme?: AppTheme,
  zoomLevel?: number,
): SettingsDraft {
  // Show absolute path: if stored path is empty, show default using project path
  // If stored path is relative (legacy), prepend project path
  // If stored path is absolute, show as-is
  let displayPath = scheduledImport.path || ""
  if (!displayPath && projectPath) {
    displayPath = `${projectPath}/raw/sources`
  } else if (displayPath && projectPath && !displayPath.startsWith("/") && !displayPath.match(/^[a-zA-Z]:[/\\]/)) {
    // Legacy relative path - prepend project path for display
    displayPath = `${projectPath}/${displayPath}`
  }

  return {
    provider: llm.provider,
    apiKey: llm.apiKey,
    model: llm.model,
    ollamaUrl: llm.ollamaUrl,
    customEndpoint: llm.customEndpoint,
    azureApiVersion: llm.azureApiVersion ?? "2024-10-21",
    azureModelFamily: llm.azureModelFamily ?? "auto",
    maxContextSize: llm.maxContextSize ?? 204800,
    apiMode: llm.apiMode,
    reasoning: llm.reasoning,
    ingestReasoning: llm.ingestReasoning,
    localCliIsolation: llm.localCliIsolation === true,
    embeddingEnabled: embed.enabled,
    embeddingMode: embed.mode ?? "cloud",
    embeddingEndpoint: embed.endpoint,
    embeddingApiKey: embed.apiKey,
    embeddingModel: embed.model,
    embeddingOutputDimensionality: embed.outputDimensionality,
    embeddingLocalModel: embed.local?.model ?? "nomic-embed-text",
    embeddingLocalDimension: embed.local?.dimension ?? 768,
    embeddingModelSource: embed.local?.modelSource ?? "cn-mirror",
    embeddingMaxChunkChars: embed.maxChunkChars,
    embeddingOverlapChunkChars: embed.overlapChunkChars,
    embeddingConcurrency: clampUserConcurrency(embed.concurrency ?? 1),
    embeddingBatchSize: embed.batchSize ?? 1,
    embeddingExtraHeaders: embed.extraHeaders ?? {},
    multimodalEnabled: multimodal.enabled,
    multimodalUseMainLlm: multimodal.useMainLlm,
    multimodalProvider: multimodal.provider,
    multimodalApiKey: multimodal.apiKey,
    multimodalModel: multimodal.model,
    multimodalOllamaUrl: multimodal.ollamaUrl,
    multimodalCustomEndpoint: multimodal.customEndpoint,
    multimodalAzureApiVersion: multimodal.azureApiVersion ?? "2024-10-21",
    multimodalAzureModelFamily: multimodal.azureModelFamily ?? "auto",
    multimodalApiMode: multimodal.apiMode,
    multimodalConcurrency: clampUserConcurrency(multimodal.concurrency, 4),
    outputLanguage,
    maxHistoryMessages,
    proxyEnabled: proxy.enabled,
    proxyUrl: proxy.url,
    proxyBypassLocal: proxy.bypassLocal,
    proxyAcceptInvalidCerts: proxy.acceptInvalidCerts === true,
    scheduledImportEnabled: scheduledImport.enabled,
    scheduledImportPath: displayPath,
    scheduledImportInterval: scheduledImport.interval,
    sourceWatchConfig: normalizeSourceWatchConfig(sourceWatch),
    sourceWatchAllProjects,
    pdfEngine: pdfEngine.activeEngine,
    pdfModelSource: pdfEngine.modelSource,
    pdfDoclingEndpoint: pdfEngine.docling.endpoint || "",
    pdfMarkerEndpoint: pdfEngine.marker.endpoint || "",
    pdfPaddleocrLanguage: pdfEngine.paddleocr.language || "ch",
    pdfPdfmuxQuality: pdfEngine.pdfmux.quality || "standard",
    mineruBackend: mineru.backend || "cloud",
    mineruLocalEndpoint:
      mineru.localEndpoint || "http://127.0.0.1:8000",
    mineruLocalToken: mineru.localToken || "",
    mineruLocalBackend: mineru.localBackend || "hybrid-engine",
    mineruLocalEffort: mineru.localEffort || "medium",
    mineruLocalParseMethod: mineru.localParseMethod || "auto",
    mineruLocalLanguage: mineru.localLanguage || "ch",
    mineruLocalFormulaEnabled: mineru.localFormulaEnabled !== false,
    mineruLocalTableEnabled: mineru.localTableEnabled !== false,
    mineruLocalImageAnalysis: mineru.localImageAnalysis !== false,
    mineruLocalServerUrl: mineru.localServerUrl || "",
    mineruToken: mineru.token,
    mineruModelVersion: mineru.modelVersion,
    apiEnabled: apiConfig.enabled,
    apiAllowUnauthenticated: apiConfig.allowUnauthenticated,
    apiAllowLanAccess: apiConfig.allowLanAccess,
    apiMcpEnabled: apiConfig.mcpEnabled,
    apiToken: apiConfig.token,
    autostart: generalConfig.autostart,
    closeBehavior: generalConfig.closeBehavior,
    uiLanguage,
    theme: theme ?? "system",
    zoomLevel: zoomLevel ?? useZoomStore.getState().level,
  }
}

export function SettingsView() {
  const { t } = useTranslation()
  const project = useWikiStore((s) => s.project)
  const llmConfig = useWikiStore((s) => s.llmConfig)
  const setLlmConfig = useWikiStore((s) => s.setLlmConfig)
  const embeddingConfig = useWikiStore((s) => s.embeddingConfig)
  const setEmbeddingConfig = useWikiStore((s) => s.setEmbeddingConfig)
  const multimodalConfig = useWikiStore((s) => s.multimodalConfig)
  const setMultimodalConfig = useWikiStore((s) => s.setMultimodalConfig)
  const outputLanguage = useWikiStore((s) => s.outputLanguage)
  const setOutputLanguage = useWikiStore((s) => s.setOutputLanguage)
  const proxyConfig = useWikiStore((s) => s.proxyConfig)
  const setProxyConfig = useWikiStore((s) => s.setProxyConfig)
  const scheduledImportConfig = useWikiStore((s) => s.scheduledImportConfig)
  const setScheduledImportConfig = useWikiStore((s) => s.setScheduledImportConfig)
  const sourceWatchConfig = useWikiStore((s) => s.sourceWatchConfig)
  const setSourceWatchConfig = useWikiStore((s) => s.setSourceWatchConfig)
  const sourceWatchAllProjects = useWikiStore((s) => s.sourceWatchAllProjects)
  const setSourceWatchAllProjects = useWikiStore((s) => s.setSourceWatchAllProjects)
  const mineruConfig = useWikiStore((s) => s.mineruConfig)
  const setMineruConfig = useWikiStore((s) => s.setMineruConfig)
  const pdfEngineConfig = useWikiStore((s) => s.pdfEngineConfig)
  const setPdfEngineConfig = useWikiStore((s) => s.setPdfEngineConfig)
  const apiConfig = useWikiStore((s) => s.apiConfig)
  const setApiConfig = useWikiStore((s) => s.setApiConfig)
  const generalConfig = useWikiStore((s) => s.generalConfig)
  const setGeneralConfig = useWikiStore((s) => s.setGeneralConfig)
  const maxHistoryMessages = useChatStore((s) => s.maxHistoryMessages)
  const setMaxHistoryMessages = useChatStore((s) => s.setMaxHistoryMessages)
  // Drives the red dot next to the "About" row in the settings
  // sidebar. Uses `hasAvailableUpdate` (NOT `shouldShowUpdateBanner`)
  // so the indicator remains even after the user dismisses the
  // top banner — the user explicitly asked for the gear/About dots
  // to keep showing as a signpost so they can find the update
  // again later. The top banner stays gated by the dismiss
  // preference so the more aggressive interruption only fires once
  // per version.
  const updateAvailable = useUpdateStore((s) => hasAvailableUpdate(s))

  const [active, setActive] = useState<CategoryId>("llm")
  const [saved, setSaved] = useState(false)
  const [saveError, setSaveError] = useState<string | null>(null)
  const [currentTheme, setCurrentTheme] = useState<AppTheme>("system")
  const [draft, setDraftState] = useState<SettingsDraft>(() =>
    initialDraft(
      llmConfig,
      embeddingConfig,
      multimodalConfig,
      outputLanguage,
      proxyConfig,
      scheduledImportConfig,
      sourceWatchConfig,
      sourceWatchAllProjects,
      mineruConfig,
      pdfEngineConfig,
      apiConfig,
      generalConfig,
      maxHistoryMessages,
      i18n.language,
      project?.path,
    ),
  )

  // Load theme on mount
  useEffect(() => {
    loadTheme().then((theme) => {
      if (theme) {
        setCurrentTheme(theme)
        setDraftState((prev) => ({ ...prev, theme }))
      }
    }).catch(() => {})
  }, [])

  useEffect(() => {
    let cancelled = false
    Promise.allSettled([
      loadSourceWatchConfig(project?.id),
      loadSourceWatchAllProjects(),
    ]).then(([configResult, allProjectsResult]) => {
      if (cancelled) return
      const config = configResult.status === "fulfilled"
        ? configResult.value
        : normalizeSourceWatchConfig()
      const allProjects = allProjectsResult.status === "fulfilled"
        ? allProjectsResult.value
        : false
      const normalized = normalizeSourceWatchConfig(config)
      setSourceWatchConfig(normalized)
      setSourceWatchAllProjects(allProjects)
      // Ingest concurrency is no longer part of the watch config — it is a
      // global, immediately-applied setting owned by App/Settings.
      setDraftState((prev) => ({
        ...prev,
        sourceWatchConfig: normalized,
        sourceWatchAllProjects: allProjects,
      }))
    })
    return () => {
      cancelled = true
    }
  }, [project?.id, setSourceWatchAllProjects, setSourceWatchConfig])

  // Resync draft from store if it changes out-of-band (e.g. project switch).
  // IMPORTANT: keep the current draft.uiLanguage instead of re-reading
  // `i18n.language`. handleSave calls multiple zustand setters before it
  // calls `i18n.changeLanguage` at the end, and each setter triggers this
  // effect mid-save — which used to clobber the user's pending language
  // pick with the still-stale `i18n.language`. The next save would then
  // see draft.uiLanguage out of sync with i18n.language and silently
  // revert the UI to the previous language.
  // Same applies to zoomLevel — preserve the user's pending value through
  // the resync so mid-save store updates don't revert the input.
  // Same again for autostart/closeBehavior: the General section's concurrency
  // inputs write `generalConfig` on every keystroke (design doc 需求 5 / E5),
  // and rebuilding the draft from that store value would throw away an
  // unsaved close-behavior pick. `generalConfig` is deliberately NOT in the
  // dependency list — it no longer feeds any other draft field, and reacting
  // to it would reset unrelated drafts (provider keys, watch filters …) while
  // the user is editing them.
  useEffect(() => {
    setDraftState((prev) => ({
      ...initialDraft(
        llmConfig,
        embeddingConfig,
        multimodalConfig,
        outputLanguage,
        proxyConfig,
        scheduledImportConfig,
        sourceWatchConfig,
        sourceWatchAllProjects,
        mineruConfig,
        pdfEngineConfig,
        apiConfig,
        generalConfig,
        maxHistoryMessages,
        prev.uiLanguage,
        project?.path,
        prev.theme,
        prev.zoomLevel,
      ),
      autostart: prev.autostart,
      closeBehavior: prev.closeBehavior,
    }))
  }, [
    llmConfig,
    embeddingConfig,
    multimodalConfig,
    outputLanguage,
    proxyConfig,
    scheduledImportConfig,
    sourceWatchConfig,
    sourceWatchAllProjects,
    mineruConfig,
    pdfEngineConfig,
    apiConfig,
    maxHistoryMessages,
    project,
  ])

  const setDraft: DraftSetter = useCallback((key, value) => {
    setSaveError(null)
    setDraftState((prev) => ({ ...prev, [key]: value }))
  }, [])

  useEffect(() => {
    setSaveError(null)
  }, [active])

  const [rebuildPrompt, setRebuildPrompt] = useState<{ open: boolean; config: EmbeddingConfig | null }>({
    open: false,
    config: null,
  })

  const handleRebuildNow = useCallback(async () => {
    const targetProject = project
    const config = rebuildPrompt.config
    setRebuildPrompt({ open: false, config: null })
    if (!targetProject || !config) return
    try {
      const { embedAllPages } = await import("@/lib/embedding")
      await embedAllPages(targetProject.path, config, undefined, { clearExisting: true })
      clearEmbeddingStale()
    } catch (err) {
      console.error("[settings] embedding rebuild failed:", err)
    }
  }, [project, rebuildPrompt.config])

  const handleRebuildLater = useCallback(() => {
    setRebuildPrompt({ open: false, config: null })
    markEmbeddingStale(project?.path)
  }, [project?.path])

  const handleSave = useCallback(async () => {
    setSaveError(null)
    const {
      saveLlmConfig,
      loadLlmConfig,
      saveEmbeddingConfig,
      loadEmbeddingConfig,
      saveMultimodalConfig,
      loadMultimodalConfig,
      saveOutputLanguage,
      loadOutputLanguage,
      saveProxyConfig,
      loadProxyConfig,
      saveScheduledImportConfig,
      loadScheduledImportConfig,
      saveSourceWatchConfig,
      saveSourceWatchAllProjects,
      saveMineruConfig,
      loadMineruConfig,
      savePdfEngineConfig,
      loadPdfEngineConfig,
      saveApiConfig,
      loadApiConfig,
      saveGeneralConfig,
      loadGeneralConfig,
      saveZoomLevel,
      loadZoomLevel,
    } = await import("@/lib/project-store")

    const newLlm = {
      provider: draft.provider,
      apiKey: draft.apiKey,
      model: draft.model,
      ollamaUrl: draft.ollamaUrl,
      customEndpoint: draft.customEndpoint,
      azureApiVersion: draft.provider === "azure" ? draft.azureApiVersion.trim() : undefined,
      azureModelFamily: draft.provider === "azure" ? draft.azureModelFamily : undefined,
      maxContextSize: draft.maxContextSize,
      apiMode: draft.provider === "custom" ? draft.apiMode : undefined,
      reasoning: draft.reasoning,
      ingestReasoning: draft.ingestReasoning,
      localCliIsolation: draft.localCliIsolation,
    }
    const newEmbed = embeddingConfigFromDraft(draft)
    const newMultimodal = {
      enabled: draft.multimodalEnabled,
      useMainLlm: draft.multimodalUseMainLlm,
      provider: draft.multimodalProvider,
      apiKey: draft.multimodalApiKey,
      model: draft.multimodalModel,
      ollamaUrl: draft.multimodalOllamaUrl,
      customEndpoint: draft.multimodalCustomEndpoint,
      azureApiVersion: draft.multimodalProvider === "azure" ? draft.multimodalAzureApiVersion.trim() : undefined,
      azureModelFamily: draft.multimodalProvider === "azure" ? draft.multimodalAzureModelFamily : undefined,
      apiMode: draft.multimodalProvider === "custom" ? draft.multimodalApiMode : undefined,
      // Clamp hand-edited persisted values at the shared application limit.
      concurrency: clampUserConcurrency(draft.multimodalConcurrency || 4),
    }

    const newProxy = {
      enabled: draft.proxyEnabled,
      url: draft.proxyUrl.trim(),
      bypassLocal: draft.proxyBypassLocal,
      acceptInvalidCerts: draft.proxyAcceptInvalidCerts,
    }
    const newSourceWatch = normalizeSourceWatchConfig(draft.sourceWatchConfig)
    const newScheduledImport = {
      enabled: draft.scheduledImportEnabled,
      path: draft.scheduledImportPath,
      interval: Math.max(1, Math.min(1440, draft.scheduledImportInterval || 60)),
      lastScan: scheduledImportConfig.lastScan,
    }
    const newMineruConfig = {
      // MinerU is only "on" while it is the selected engine — the engine
      // radio replaced the old enable checkbox.
      enabled: draft.pdfEngine === "mineru",
      backend: draft.mineruBackend,
      localEndpoint: draft.mineruLocalEndpoint.trim(),
      localToken: draft.mineruLocalToken.trim(),
      localBackend: draft.mineruLocalBackend,
      localEffort: draft.mineruLocalEffort,
      localParseMethod: draft.mineruLocalParseMethod,
      localLanguage: draft.mineruLocalLanguage.trim(),
      localFormulaEnabled: draft.mineruLocalFormulaEnabled,
      localTableEnabled: draft.mineruLocalTableEnabled,
      localImageAnalysis: draft.mineruLocalImageAnalysis,
      localServerUrl: draft.mineruLocalServerUrl.trim(),
      token: draft.mineruToken.trim(),
      modelVersion: draft.mineruModelVersion,
    }
    const newPdfEngineConfig = {
      activeEngine: draft.pdfEngine,
      modelSource: draft.pdfModelSource,
      mineru: newMineruConfig,
      docling: { endpoint: draft.pdfDoclingEndpoint.trim() },
      marker: { endpoint: draft.pdfMarkerEndpoint.trim() },
      paddleocr: { language: draft.pdfPaddleocrLanguage.trim() || "ch" },
      pdfmux: { quality: draft.pdfPdfmuxQuality },
    }
    const newApiConfig = {
      // Preserve hand-configured options (e.g. proxyAllowPrivate) that have no
      // dedicated settings control.
      ...apiConfig,
      enabled: draft.apiEnabled,
      allowUnauthenticated: draft.apiAllowUnauthenticated,
      allowLanAccess: draft.apiAllowLanAccess,
      mcpEnabled: draft.apiMcpEnabled,
      token: draft.apiToken.trim(),
    }
    // Merge instead of rebuild: `parsingConcurrency`/`ingestConcurrency` are
    // written straight to the store by the General section's live controls
    // (design doc 需求 5 / E2), and `setGeneralConfig` below replaces the whole
    // object — a fresh literal would silently revert them to the defaults.
    // Read the store LIVE instead of the `generalConfig` subscription: this
    // callback is memoized (`useCallback`), so a live concurrency write landing
    // between the last render and this click would otherwise save a stale
    // snapshot. The two draft fields stay captured — they are pending edits.
    const newGeneralConfig = {
      ...useWikiStore.getState().generalConfig,
      autostart: draft.autostart,
      closeBehavior: draft.closeBehavior,
    }

    // Push all config values to zustand before any awaited save below. The
    // settings draft resync effect runs after store updates; if any config stays
    // stale until later in the save sequence, that resync can briefly restore
    // the old value and make the UI look like saving reverted the user's edit.
    setLlmConfig(newLlm)
    setEmbeddingConfig(newEmbed)
    setMultimodalConfig(newMultimodal)
    setOutputLanguage(draft.outputLanguage as typeof outputLanguage)
    setProxyConfig(newProxy)
    setSourceWatchConfig(newSourceWatch)
    setSourceWatchAllProjects(draft.sourceWatchAllProjects)
    setScheduledImportConfig(newScheduledImport)
    setMaxHistoryMessages(draft.maxHistoryMessages)
    setMineruConfig(newMineruConfig)
    setPdfEngineConfig(newPdfEngineConfig)
    setApiConfig(newApiConfig)
    setGeneralConfig(newGeneralConfig)

    try {
      await saveLlmConfig(newLlm)
      await saveEmbeddingConfig(newEmbed)
      await saveMultimodalConfig(newMultimodal)
      await saveOutputLanguage(draft.outputLanguage as typeof outputLanguage, project?.id)
      await saveProxyConfig(newProxy)
      await saveSourceWatchConfig(newSourceWatch, project?.id)
      await saveSourceWatchAllProjects(draft.sourceWatchAllProjects)
      if (project) {
        const {
          startAllProjectFileSync,
          startProjectFileSync,
          stopAllProjectFileSync,
          stopProjectFileSync,
        } = await import("@/lib/project-file-sync")
        if (newSourceWatch.enabled) {
          await startProjectFileSync(project, newSourceWatch).catch((err) =>
            console.error("Failed to start project file sync:", err)
          )
        } else {
          await stopProjectFileSync()
        }
        if (draft.sourceWatchAllProjects) {
          startAllProjectFileSync(project)
        } else {
          stopAllProjectFileSync()
        }
      }
      // Apply the proxy env vars LIVE so the next outbound request
      // picks them up — no app restart needed. tauri-plugin-http
      // builds a fresh reqwest client per fetch and reqwest reads
      // env vars at build time, so changing them here is enough.
      try {
        await invoke<string>("set_proxy_env", { config: newProxy })
      } catch (err) {
        console.warn("[proxy] live update failed; restart will still apply:", err)
      }

      if (project) {
        await saveScheduledImportConfig(project.path, newScheduledImport)
        const { startScheduledImport } = await import("@/lib/scheduled-import")
        // Keep the cross-project scheduler alive even if the current
        // project's own monitor was just disabled.
        startScheduledImport(project, newScheduledImport)
      }

      await saveMineruConfig(newMineruConfig)
      await savePdfEngineConfig(newPdfEngineConfig)

      // The Rust side reads `apiConfig.{enabled,token,mcpEnabled,allowLanAccess}` from this
      // same `app-state.json` via a 5s cache, so saved changes propagate within
      // that window without any IPC round-trip. Bind-address changes still
      // require an app restart because the server sockets are already open.
      await saveApiConfig(newApiConfig)
      try {
        await invoke<string>("api_server_reload_config")
      } catch (err) {
        console.warn("[api] failed to reload API server config cache:", err)
      }

      await saveGeneralConfig(newGeneralConfig)
      try {
        if (newGeneralConfig.autostart) {
          await enableAutostart()
        } else {
          await disableAutostart()
        }
      } catch (err) {
        console.warn("[general] failed to update autostart:", err)
      }
      try {
        await invoke<string>("set_close_behavior", { value: newGeneralConfig.closeBehavior })
      } catch (err) {
        console.warn("[general] failed to update close behavior:", err)
      }

      if (draft.uiLanguage !== i18n.language) {
        await i18n.changeLanguage(draft.uiLanguage)
        await saveLanguage(draft.uiLanguage)
      }

      // Save theme
      if (draft.theme !== currentTheme) {
        await saveTheme(draft.theme)
        setCurrentTheme(draft.theme)
        // Apply theme immediately
        applyTheme(draft.theme)
      }

      // Apply zoom level
      useZoomStore.getState().setLevel(draft.zoomLevel)
      await saveZoomLevel(draft.zoomLevel)

      setSaved(true)
      setTimeout(() => setSaved(false), 2000)
      if (draft.embeddingEnabled && embeddingConfigsAffectVectors(embeddingConfig, newEmbed)) {
        setRebuildPrompt({ open: true, config: newEmbed })
      }
    } catch (err) {
      const message = err instanceof Error ? err.message : String(err)
      console.error("[settings] failed to save settings:", err)
      const resultValue = <T,>(result: PromiseSettledResult<T>, fallback: T): T =>
        result.status === "fulfilled" ? result.value : fallback
      try {
        const [
          persistedLlm,
          persistedEmbedding,
          persistedMultimodal,
          persistedOutputLanguage,
          persistedProxy,
          persistedSourceWatch,
          persistedSourceWatchAllProjects,
          persistedScheduledImport,
          persistedMineru,
          persistedPdfEngine,
          persistedApi,
          persistedGeneral,
          persistedZoom,
        ] = await Promise.allSettled([
          loadLlmConfig(),
          loadEmbeddingConfig(),
          loadMultimodalConfig(),
          loadOutputLanguage(project?.id),
          loadProxyConfig(),
          loadSourceWatchConfig(project?.id),
          loadSourceWatchAllProjects(),
          project ? loadScheduledImportConfig(project.path) : Promise.resolve(null),
          loadMineruConfig(),
          loadPdfEngineConfig(),
          loadApiConfig(),
          loadGeneralConfig(),
          loadZoomLevel(),
        ] as const)
        setLlmConfig(resultValue(persistedLlm, null) ?? llmConfig)
        setEmbeddingConfig(resultValue(persistedEmbedding, null) ?? embeddingConfig)
        setMultimodalConfig(resultValue(persistedMultimodal, null) ?? multimodalConfig)
        setOutputLanguage((resultValue(persistedOutputLanguage, null) ?? outputLanguage) as typeof outputLanguage)
        setProxyConfig(resultValue(persistedProxy, null) ?? proxyConfig)
        setSourceWatchConfig(resultValue(persistedSourceWatch, sourceWatchConfig))
        setSourceWatchAllProjects(
          resultValue(persistedSourceWatchAllProjects, sourceWatchAllProjects),
        )
        setScheduledImportConfig(resultValue(persistedScheduledImport, null) ?? scheduledImportConfig)
        setMaxHistoryMessages(maxHistoryMessages)
        setMineruConfig(resultValue(persistedMineru, null) ?? mineruConfig)
        setPdfEngineConfig(resultValue(persistedPdfEngine, null) ?? pdfEngineConfig)
        setApiConfig(resultValue(persistedApi, null) ?? apiConfig)
        setGeneralConfig(resultValue(persistedGeneral, generalConfig))
        useZoomStore.getState().setLevel(resultValue(persistedZoom, useZoomStore.getState().level))
      } catch (reloadErr) {
        console.warn("[settings] failed to reload persisted settings after save failure:", reloadErr)
      }
      setSaveError(message || "unknown error")
    }
  }, [
    draft,
    project,
    llmConfig,
    embeddingConfig,
    multimodalConfig,
    outputLanguage,
    proxyConfig,
    sourceWatchConfig,
    sourceWatchAllProjects,
    scheduledImportConfig,
    mineruConfig,
    pdfEngineConfig,
    apiConfig,
    generalConfig,
    maxHistoryMessages,
    setLlmConfig,
    setEmbeddingConfig,
    setMultimodalConfig,
    setOutputLanguage,
    setProxyConfig,
    setScheduledImportConfig,
    setSourceWatchConfig,
    setSourceWatchAllProjects,
    setMineruConfig,
    setPdfEngineConfig,
    setApiConfig,
    setGeneralConfig,
    setMaxHistoryMessages,
    currentTheme,
  ])

  const body = useMemo(() => {
    switch (active) {
      case "general":
        return <GeneralSection draft={draft} setDraft={setDraft} />
      case "llm":
        // The LLM section manages its own store state (per-provider
        // configs + active preset) and persists directly — it bypasses
        // the shared draft / global Save button.
        return <LlmProviderSection />
      case "embedding":
        return <EmbeddingSection draft={draft} setDraft={setDraft} />
      case "multimodal":
        return <MultimodalSection draft={draft} setDraft={setDraft} />
      case "web-search":
        return <WebSearchSection />
      case "network":
        return <NetworkSection draft={draft} setDraft={setDraft} />
      case "source-watch":
        return <SourceWatchSection draft={draft} setDraft={setDraft} projectReady={!!project} />
      case "scheduled-import":
        return <ScheduledImportSection draft={draft} setDraft={setDraft} />
      case "pdfEngine":
        return <PdfEngineSection draft={draft} setDraft={setDraft} />
      case "api-server":
        return <ApiServerSection draft={draft} setDraft={setDraft} />
      case "output":
        return <OutputSection draft={draft} setDraft={setDraft} />
      case "interface":
        return <InterfaceSection draft={draft} setDraft={setDraft} onThemeChange={applyTheme} />
      case "maintenance":
        return <MaintenanceSection />
      case "changelog":
        return <ChangelogSection />
      case "about":
        return <AboutSection />
    }
  }, [active, draft, setDraft])

  return (
    <div className="flex h-full overflow-hidden">
      {/* Sidebar — category nav. Matches the IconSidebar's pill-on-accent
          pattern so the two navigational surfaces feel like one app. */}
      <aside className="flex w-56 shrink-0 flex-col border-r bg-muted/30">
        <div className="px-4 pb-2 pt-4 text-[11px] font-semibold uppercase tracking-wider text-muted-foreground">
          {t("settings.title")}
        </div>
        <nav className="flex-1 overflow-y-auto px-2 pb-3">
          {CATEGORIES.map((c) => {
            const Icon = c.icon
            const isActive = c.id === active
            // Mirror the gear-icon dot inside the settings sidebar
            // so the user can find which sub-section the update
            // notification is pointing at. Update info lives in
            // the About panel, so the dot follows the About row.
            // Same store, same gating — once dismissed, both
            // disappear together.
            const showUpdateDot =
              c.id === "about" && updateAvailable
            return (
              <button
                key={c.id}
                type="button"
                onClick={() => setActive(c.id)}
                aria-current={isActive ? "page" : undefined}
                className={`group mb-0.5 flex w-full items-center gap-2.5 rounded-md px-2.5 py-1.5 text-sm transition-colors ${
                  isActive
                    ? "bg-foreground/[0.08] font-medium text-foreground ring-1 ring-border/70"
                    : "text-muted-foreground hover:bg-accent/50 hover:text-accent-foreground"
                }`}
              >
                <Icon
                  className={`h-4 w-4 shrink-0 transition-colors ${
                    isActive ? "text-primary" : "text-muted-foreground/80 group-hover:text-accent-foreground"
                  }`}
                />
                <span className="truncate">{t(c.labelKey)}</span>
                {showUpdateDot && (
                  <span
                    className="ml-auto h-2 w-2 shrink-0 rounded-full bg-red-500"
                    aria-label={t("nav.updateAvailable")}
                    title={t("nav.updateAvailable")}
                  />
                )}
              </button>
            )
          })}
        </nav>
      </aside>

      {/* Content */}
      <div className="flex flex-1 flex-col overflow-hidden">
        <div className="flex-1 overflow-y-auto px-8 py-6">
          <div className="mx-auto max-w-2xl">{body}</div>
        </div>

        {/* Global Save bar hidden for sections that persist inline:
            - "llm" saves per-row on every edit (independent per-preset state)
            - "about" has no draft-bound fields */}
        {active !== "about" && active !== "llm" && (
          <div className="shrink-0 border-t bg-background/80 backdrop-blur px-8 py-3">
            <div className="mx-auto flex max-w-2xl items-center justify-between gap-4">
              <p className={`text-xs ${saveError ? "text-destructive" : "text-muted-foreground"}`}>
                {saveError
                  ? t("settings.saveFailed")
                  : saved
                    ? t("settings.savedTick")
                    : t("settings.changeHint")}
              </p>
              <Button onClick={handleSave}>
                {saved ? t("settings.saved") : t("settings.save")}
              </Button>
            </div>
          </div>
        )}
      </div>

      <Dialog
        open={rebuildPrompt.open}
        onOpenChange={(next) => {
          if (!next) handleRebuildLater()
        }}
      >
        <DialogContent className="sm:max-w-md">
          <DialogHeader>
            <DialogTitle>{t("settings.sections.embedding.rebuildPromptTitle")}</DialogTitle>
            <DialogDescription>{t("settings.sections.embedding.rebuildPromptBody")}</DialogDescription>
          </DialogHeader>
          <DialogFooter>
            <Button variant="outline" onClick={handleRebuildLater}>
              {t("settings.sections.embedding.rebuildConfirmLater")}
            </Button>
            <Button onClick={() => void handleRebuildNow()}>
              {t("settings.sections.embedding.rebuildConfirmImmediate")}
            </Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>
    </div>
  )
}
