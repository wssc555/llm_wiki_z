import { useState, useEffect, useRef } from "react"
import { open } from "@/lib/transport"
import { invoke } from "@/lib/transport"
import { disableAutostart, enableAutostart, isAutostartEnabled } from "@/lib/transport"
import { resetEventSource } from "@/lib/transport"
import i18n from "@/i18n"
import { useTranslation } from "react-i18next"
import { uploadProjectArchive } from "@/lib/transport"
import { pickLocalFile } from "@/lib/pick-local-file"
import { useWikiStore } from "@/stores/wiki-store"
import { useReviewStore } from "@/stores/review-store"
import { useLintStore } from "@/stores/lint-store"
import { useChatStore } from "@/stores/chat-store"
import { BASE_FONT_SIZE_PX, useZoomStore } from "@/stores/zoom-store"
import { openProject } from "@/commands/fs"
import { getLastProject, getRecentProjects, saveLastProject, loadLlmConfig, loadLanguage, loadSearchApiConfig, loadEmbeddingConfig, loadMineruConfig, loadPdfEngineConfig, loadMultimodalConfig, loadOutputLanguage, loadProviderConfigs, loadCustomLlmPresets, loadActivePresetId, loadTaskModelRouting, loadProjectLlmOverride, loadProxyConfig, loadScheduledImportConfig, saveScheduledImportConfig, loadSourceWatchAllProjects, loadSourceWatchConfig, loadApiConfig, loadGeneralConfig, loadZoomLevel } from "@/lib/project-store"
import { loadReviewItems, loadLintItems, loadChatHistory, loadChatPreferences } from "@/lib/persist"
import { setupAutoSave } from "@/lib/auto-save"
import { setupReviewRebuildGate } from "@/lib/review-rebuild-gate"
import { startClipWatcher } from "@/lib/clip-watcher"
import { DEFAULT_SOURCE_WATCH_CONFIG } from "@/lib/source-watch-config"
import { useGlobalShortcut } from "@/hooks/use-global-shortcut"
import { AppLayout } from "@/components/layout/app-layout"
import { WelcomeScreen } from "@/components/project/welcome-screen"
import { CreateProjectDialog } from "@/components/project/create-project-dialog"
import { ServerFolderPickerDialog } from "@/components/project/server-folder-picker-dialog"
import { LoginGate } from "@/components/auth/login-gate"
import { authStatus, clearSessionToken, type AuthStatus } from "@/lib/auth"
import { startBackendConnectionMonitor } from "@/lib/backend-connection"
import { apiUrl, authHeaders } from "@/lib/transport/runtime"
import type { WikiProject } from "@/types/wiki"
import { useAppDialog } from "@/stores/app-dialog-store"
import { useAuthStore } from "@/stores/auth-store"

function applyDocumentZoom(level: number) {
  document.documentElement.style.fontSize = `${BASE_FONT_SIZE_PX * level}px`
}

function App() {
  const { t } = useTranslation()
  const appDialog = useAppDialog()
  const project = useWikiStore((s) => s.project)
  const setProject = useWikiStore((s) => s.setProject)
  const setFileTree = useWikiStore((s) => s.setFileTree)
  const setSelectedFile = useWikiStore((s) => s.setSelectedFile)
  const setActiveView = useWikiStore((s) => s.setActiveView)
  const zoomLevel = useZoomStore((s) => s.level)
  const [showCreateDialog, setShowCreateDialog] = useState(false)
  const [loading, setLoading] = useState(true)
  const authEpoch = useAuthStore((s) => s.epoch)
  const [gateStatus, setGateStatus] = useState<AuthStatus | null>(null)
  const [authReady, setAuthReady] = useState(false)
  const initStartedRef = useRef(false)

  useEffect(() => startBackendConnectionMonitor(), [])

  // Password gate: the server's `authenticated` verdict is authoritative; the
  // local expiry check only cleans up stale storage. Re-runs whenever the
  // transport sees a 401 (or the SSE stream errors) and bumps `authEpoch`.
  useEffect(() => {
    let alive = true
    let retries = 0
    function probe() {
      authStatus()
        .then((status) => {
          if (!alive) return
          if (!status.configured || !status.authenticated) {
            // Reset flow (auth.json deleted): drop the stale session token so
            // it cannot shadow the freshly injected bootstrap token. A
            // configured-but-unauthenticated verdict means the server
            // rejected the presented token — clear it too, and reset the SSE
            // source whose URL still carries the dead token (a fresh one is
            // created after re-login).
            clearSessionToken()
            resetEventSource()
            setGateStatus(status)
            setAuthReady(false)
            setLoading(false)
            return
          }
          setGateStatus(null)
          setAuthReady(true)
        })
        .catch(() => {
          if (!alive) return
          // Transport failure (e.g. the server is restarting): retry briefly
          // before failing closed with the lock screen.
          if (retries < 2) {
            retries += 1
            window.setTimeout(probe, 2000)
            return
          }
          console.warn("[auth] failed to check login status")
          setGateStatus({
            configured: true,
            authenticated: false,
            locked: false,
            retryAfter: 0,
          })
          setAuthReady(false)
          setLoading(false)
        })
    }
    probe()
    return () => {
      alive = false
    }
  }, [authEpoch])

  function handleAuthenticated() {
    setGateStatus(null)
    // First-run setup gates the app before init() has run; show the loading
    // screen again until startup hydration completes. A re-login after a 401
    // keeps the already-hydrated stores, so no reload flash is needed.
    if (!initStartedRef.current) setLoading(true)
    setAuthReady(true)
  }

  function isCurrentProject(proj: WikiProject): boolean {
    const current = useWikiStore.getState().project
    return current?.id === proj.id && current.path === proj.path
  }

  async function hydrateProjectChatStore(proj: WikiProject): Promise<void> {
    try {
      const activeBeforeLoad = useChatStore.getState().activeConversationId
      const savedChat = await loadChatHistory(proj.path)
      if (!isCurrentProject(proj)) return
      const stateAfterLoad = useChatStore.getState()
      const activeChangedDuringLoad = stateAfterLoad.activeConversationId !== activeBeforeLoad
      if (savedChat.conversations.length > 0) {
        const existingConversations = activeChangedDuringLoad ? stateAfterLoad.conversations : []
        const existingMessages = activeChangedDuringLoad ? stateAfterLoad.messages : []
        const mergedConversations = [
          ...existingConversations,
          ...savedChat.conversations.filter(
            (conversation) => !existingConversations.some((existing) => existing.id === conversation.id)
          ),
        ]
        const mergedMessages = [
          ...existingMessages,
          ...savedChat.messages.filter(
            (message) => !existingMessages.some((existing) => existing.id === message.id)
          ),
        ]
        useChatStore.getState().setConversations(mergedConversations)
        useChatStore.getState().setMessages(mergedMessages)
        const sorted = [...savedChat.conversations].sort((a, b) => b.updatedAt - a.updatedAt)
        if (!activeChangedDuringLoad && sorted[0]) {
          useChatStore.getState().setActiveConversation(sorted[0].id)
        }
      }
    } catch (err) {
      console.warn("[startup] failed to load chat history:", err)
    }
  }

  async function hydrateProjectSideStores(proj: WikiProject): Promise<void> {
    try {
      const savedReview = await loadReviewItems(proj.path)
      if (savedReview.length > 0 && isCurrentProject(proj)) {
        useReviewStore.getState().setItems(savedReview)
      }
    } catch (err) {
      console.warn("[startup] failed to load review items:", err)
    }

    try {
      const savedLint = await loadLintItems(proj.path)
      if (savedLint.length > 0 && isCurrentProject(proj)) {
        useLintStore.getState().setItems(savedLint)
      }
    } catch (err) {
      console.warn("[startup] failed to load lint items:", err)
    }
  }

  async function hydrateScheduledImportAfterOpen(proj: WikiProject): Promise<void> {
    try {
      let savedScheduledImport = null
      try {
        savedScheduledImport = await loadScheduledImportConfig(proj.path)
      } catch (err) {
        // A damaged config for the active project must not disable monitors
        // belonging to every other recent project.
        console.warn("[startup] failed to load current scheduled import config:", err)
      }
      if (!isCurrentProject(proj)) return
      if (savedScheduledImport) {
        // Migrate relative path to absolute (backward compatibility)
        let path = savedScheduledImport.path
        if (path && !path.startsWith("/") && !path.match(/^[a-zA-Z]:[/\\]/)) {
          path = `${proj.path}/${path}`
        }
        useWikiStore.getState().setScheduledImportConfig({
          ...savedScheduledImport,
          path,
        })
      } else {
        useWikiStore.getState().setScheduledImportConfig({
          enabled: false,
          path: "",
          interval: 60,
          lastScan: null,
        })
      }

      const scheduledImportConfig = useWikiStore.getState().scheduledImportConfig
      if (!isCurrentProject(proj)) return
      const { startScheduledImport } = await import("@/lib/scheduled-import")
      if (!isCurrentProject(proj)) return
      // Start the global sweep even when this project's own schedule is off;
      // recently opened projects may still have active folder monitors.
      startScheduledImport(proj, scheduledImportConfig)
    } catch (err) {
      console.warn("[startup] failed to hydrate scheduled import:", err)
    }
  }

  // Set up auto-save and clip watcher once on mount
  useEffect(() => {
    setupAutoSave()
    setupReviewRebuildGate()
    startClipWatcher()
  }, [])

  // Register global keyboard shortcuts
  // Cmd+, on macOS or Ctrl+, on Windows/Linux opens settings
  useGlobalShortcut({
    ",": {
      callback: () => setActiveView("settings"),
      allowInTextInput: true,
    },
  })

  useEffect(() => {
    // Apply interface zoom globally, including welcome/settings screens. We
    // scale the rem base instead of using transform: scale() so layout and
    // pointer coordinates remain native; fixed-pixel panels keep their caps.
    applyDocumentZoom(zoomLevel)
  }, [zoomLevel])

  // Dev-only helper for visually testing the update-banner UX.
  // Open dev tools and run:
  //   __llmwiki_testUpdateBanner()
  // to inject a fake "available" result into the update store —
  // banner appears at the top + red dot lights up the gear icon.
  // Run again with arg `false` (or call setDismissed via the store)
  // to clear. Gated on `import.meta.env.DEV` so the helper never
  // ships in production builds.
  useEffect(() => {
    if (!import.meta.env.DEV) return
    ;(async () => {
      const storeMod = await import("@/stores/update-store")
      const { useUpdateStore } = storeMod
      // Expose the live store getter on window so you can inspect
      // state from devtools when debugging banner behavior.
      ;(window as unknown as { __llmwiki_updateStore?: typeof useUpdateStore }).__llmwiki_updateStore = useUpdateStore
      ;(window as unknown as { __llmwiki_testUpdateBanner?: (clear?: boolean) => void }).__llmwiki_testUpdateBanner = (clear = false) => {
        if (clear) {
          useUpdateStore.getState().setResult(
            { kind: "up-to-date", local: __APP_VERSION__, remote: __APP_VERSION__ },
            Date.now(),
          )
          useUpdateStore.getState().setDismissed(null)
          console.log("[test] update banner cleared")
          return
        }
        useUpdateStore.getState().setResult(
          {
            kind: "available",
            local: __APP_VERSION__,
            remote: "v999.0.0",
            release: {
              name: "v999.0.0 (test)",
              tag_name: "v999.0.0",
              body:
                "Test release for banner-UX verification.\n\n" +
                "- Bigger red dot on the Settings icon\n" +
                "- Top banner with one-click dismiss\n" +
                "- Once dismissed, won't reappear for this version",
              html_url: "https://github.com/nashsu/llm_wiki/releases",
              published_at: new Date().toISOString(),
            },
          },
          Date.now(),
        )
        useUpdateStore.getState().setDismissed(null)
        console.log(
          "[test] update banner injected. Run __llmwiki_testUpdateBanner(true) to clear.",
        )
      }
    })()
  }, [])

  // Background update check — hydrate persisted user preferences, then
  // hit GitHub at most once every UPDATE_CHECK_CACHE_MS. Runs 1.5 s
  // after mount so it doesn't contend with the heaviest startup work
  // (project load, file tree, vector store init) but still surfaces
  // a new release in time for the user to notice it during their
  // first interaction. Silent on failure; the UI in Settings → About
  // lets the user retry manually.
  useEffect(() => {
    let cancelled = false
    const timer = setTimeout(async () => {
      if (cancelled) return
      try {
        const { loadUpdateCheckState, saveUpdateCheckState } = await import(
          "@/lib/project-store"
        )
        const { useUpdateStore } = await import("@/stores/update-store")
        const { checkForUpdates, UPDATE_CHECK_CACHE_MS } = await import(
          "@/lib/update-check"
        )

        const persisted = await loadUpdateCheckState()
        if (persisted) useUpdateStore.getState().hydrate(persisted)

        const state = useUpdateStore.getState()
        if (!state.enabled) {
          console.log("[update-check] skipped: user disabled auto-check in settings")
          return
        }

        const now = Date.now()
        // Cache hit requires BOTH the timestamp AND the in-memory
        // result to be present. `lastCheckedAt` is persisted to
        // disk but `lastResult` deliberately is not — keeping the
        // GitHub payload out of the persisted store keeps disk
        // size + privacy footprint small. The downside: a fresh
        // cold start has `lastResult === null` even when
        // `lastCheckedAt` is recent, in which case we MUST refetch
        // — otherwise we'd skip the check AND have no result to
        // display, leaving the banner permanently stuck off.
        // (This was the user-reported bug: "kind=none, no banner".)
        const fresh =
          state.lastCheckedAt !== null &&
          state.lastResult !== null &&
          now - state.lastCheckedAt < UPDATE_CHECK_CACHE_MS
        if (fresh) {
          const ageMin = Math.round((now - (state.lastCheckedAt ?? 0)) / 60_000)
          console.log(
            `[update-check] skipped: cache hit (last check ${ageMin} min ago, ` +
              `cache window ${UPDATE_CHECK_CACHE_MS / 60_000} min). ` +
              `Last result: kind=${state.lastResult?.kind ?? "none"}`,
          )
          return
        }

        useUpdateStore.getState().setChecking(true)
        console.log(
          `[update-check] fetching GitHub releases (local=${__APP_VERSION__})`,
        )
        const result = await checkForUpdates({
          currentVersion: __APP_VERSION__,
          repo: "nashsu/llm_wiki",
        })
        if (cancelled) return
        useUpdateStore.getState().setResult(result, Date.now())
        if (result.kind === "available") {
          console.log(
            `[update-check] update available: local=${result.local} → remote=${result.remote}`,
          )
        } else if (result.kind === "up-to-date") {
          console.log(
            `[update-check] up to date: local=${result.local}, remote latest=${result.remote}`,
          )
        } else {
          console.log(`[update-check] error: ${result.message}`)
        }
        await saveUpdateCheckState({
          enabled: useUpdateStore.getState().enabled,
          lastCheckedAt: Date.now(),
          dismissedVersion: useUpdateStore.getState().dismissedVersion,
        })
      } catch {
        // Silent — Settings → About lets the user retry manually.
      }
    }, 1500)
    return () => {
      cancelled = true
      clearTimeout(timer)
    }
  }, [])

  // Auto-open last project on startup — only after the password gate has
  // confirmed the session, and only once (re-login must not re-hydrate).
  useEffect(() => {
    if (!authReady || initStartedRef.current) return
    initStartedRef.current = true
    async function init() {
      try {
        const savedZoom = await loadZoomLevel()
        applyDocumentZoom(savedZoom)
        useZoomStore.getState().setLevel(savedZoom)

        const savedConfig = await loadLlmConfig()
        if (savedConfig) {
          useWikiStore.getState().setLlmConfig(savedConfig)
          useWikiStore.getState().setGlobalLlmConfig(savedConfig)
        }
        const savedProviderConfigs = await loadProviderConfigs()
        if (savedProviderConfigs) {
          useWikiStore.getState().setProviderConfigs(savedProviderConfigs)
        }
        const savedCustomLlmPresets = await loadCustomLlmPresets()
        useWikiStore.getState().setCustomLlmPresets(savedCustomLlmPresets)
        const savedActivePreset = await loadActivePresetId()
        if (savedActivePreset) {
          useWikiStore.getState().setActivePresetId(savedActivePreset)
          // Re-resolve the active preset's LlmConfig from (preset defaults
          // + saved overrides). Without this, preset default updates
          // (e.g. a corrected Anthropic model ID shipped in a release)
          // never reach users who are relying on defaults — their stored
          // `llmConfig` snapshot from a previous launch would keep the
          // old value. Overrides still win, so an explicit user choice
          // is preserved.
          const { findLlmPreset } = await import("@/components/settings/llm-presets")
          const { resolveConfig } = await import("@/components/settings/preset-resolver")
          const preset = findLlmPreset(savedActivePreset, savedCustomLlmPresets)
          if (preset) {
            const currentFallback = useWikiStore.getState().llmConfig
            const override = (savedProviderConfigs ?? {})[savedActivePreset]
            const resolved = resolveConfig(preset, override, currentFallback)
            useWikiStore.getState().setLlmConfig(resolved)
            useWikiStore.getState().setGlobalLlmConfig(resolved)
            const { saveLlmConfig } = await import("@/lib/project-store")
            await saveLlmConfig(resolved)
          }
        }
        const savedTaskModelRouting = await loadTaskModelRouting()
        if (savedTaskModelRouting) {
          useWikiStore.getState().setTaskModelRouting(savedTaskModelRouting)
        }
        const savedSearchConfig = await loadSearchApiConfig()
        if (savedSearchConfig) {
          useWikiStore.getState().setSearchApiConfig(savedSearchConfig)
        }
        const savedEmbeddingConfig = await loadEmbeddingConfig()
        if (savedEmbeddingConfig) {
          useWikiStore.getState().setEmbeddingConfig(savedEmbeddingConfig)
        }
        const savedMultimodalConfig = await loadMultimodalConfig()
        if (savedMultimodalConfig) {
          useWikiStore.getState().setMultimodalConfig(savedMultimodalConfig)
        }

        const savedMineruConfig = await loadMineruConfig()
        if (savedMineruConfig) {
          useWikiStore.getState().setMineruConfig(savedMineruConfig)
        }
        // The PDF engine selection supersedes the MinerU-only switch. This
        // call also migrates a legacy installation (a `mineruConfig` without a
        // `pdfEngineConfig`) onto the new shape.
        const savedPdfEngineConfig = await loadPdfEngineConfig()
        useWikiStore.getState().setPdfEngineConfig(savedPdfEngineConfig)
        const savedProxy = await loadProxyConfig()
        if (savedProxy) {
          useWikiStore.getState().setProxyConfig(savedProxy)
        }
        // Local HTTP API server config — global (single token + enable
        // flag for the whole install, not per-project). The Rust side
        // reads `apiConfig.{enabled,token,mcpEnabled,allowLanAccess}` from `app-state.json`
        // directly; this only hydrates the Zustand store so the
        // Settings UI reflects the persisted values.
        const savedApi = await loadApiConfig()
        if (savedApi) {
          useWikiStore.getState().setApiConfig({
            enabled: typeof savedApi.enabled === "boolean" ? savedApi.enabled : true,
            allowUnauthenticated:
              typeof savedApi.allowUnauthenticated === "boolean"
                ? savedApi.allowUnauthenticated
                : false,
            allowLanAccess:
              typeof savedApi.allowLanAccess === "boolean" ? savedApi.allowLanAccess : false,
            mcpEnabled:
              typeof savedApi.mcpEnabled === "boolean"
                ? savedApi.mcpEnabled
                : false,
            proxyAllowPrivate: savedApi.proxyAllowPrivate === true,
            token: typeof savedApi.token === "string" ? savedApi.token : "",
          })
        }
        const savedGeneral = await loadGeneralConfig()
        useWikiStore.getState().setGeneralConfig(savedGeneral)
        try {
          await invoke<string>("set_close_behavior", { value: savedGeneral.closeBehavior })
        } catch (err) {
          console.warn("[general] failed to hydrate close behavior:", err)
        }
        try {
          const currentAutostart = await isAutostartEnabled()
          if (savedGeneral.autostart && !currentAutostart) {
            await enableAutostart()
          } else if (!savedGeneral.autostart && currentAutostart) {
            await disableAutostart()
          }
        } catch (err) {
          console.warn("[general] failed to sync autostart:", err)
        }
        const savedLang = await loadLanguage()
        if (savedLang) {
          await i18n.changeLanguage(savedLang)
        }
        const lastProject = await getLastProject()
        if (lastProject) {
          try {
            const proj = await openProject(lastProject.path)
            await handleProjectOpened(proj)
          } catch {
            // Last project no longer valid
          }
        }
      } catch {
        // ignore init errors
      } finally {
        setLoading(false)
      }
    }
    init()
  }, [authReady])

  // Configuration changes notify the worker; it owns LLM blocking and pause.
  useEffect(() => {
    return useWikiStore.subscribe((state, prev) => {
      const llmChanged =
        state.llmConfig !== prev.llmConfig ||
        state.globalLlmConfig !== prev.globalLlmConfig ||
        state.providerConfigs !== prev.providerConfigs ||
        state.customLlmPresets !== prev.customLlmPresets ||
        state.activePresetId !== prev.activePresetId ||
        state.taskModelRouting !== prev.taskModelRouting ||
        state.projectLlmOverride !== prev.projectLlmOverride
      if (!llmChanged) return
      void (async () => {
        const response = await fetch(apiUrl("/ingest/status"), { headers: authHeaders(), cache: "no-store" })
        if (!response.ok) throw new Error(`Worker status failed (${response.status})`)
        const { status } = await response.json() as { status: { configRevision: number } }
        const { reloadIngestConfig } = await import("@/lib/ingest-queue")
        await reloadIngestConfig(status.configRevision)
      })().catch((error) => console.warn("[ingest] config notification failed:", error))
    })
  }, [])

  async function handleProjectOpened(proj: WikiProject) {
    // Flush the OUTGOING project's review/lint/chat state to disk and suspend
    // auto-save before reset empties the stores — otherwise the debounced
    // writers would persist empty arrays back over the old project's pending
    // review / deep-research items.
    const { runWithSuspendedAutoSave } = await import("@/lib/auto-save")
    await runWithSuspendedAutoSave(async () => {
      // Clear all per-project state BEFORE loading new project data
      // to prevent cross-project contamination. MUST be awaited so the
      // ingest queue / graph cache are actually cleared before the new
      // project's state is populated.
      const { resetProjectState } = await import("@/lib/reset-project-state")
      await resetProjectState()

      setProject(proj)
      const projectLlmOverride = await loadProjectLlmOverride(proj.id)
      const llmState = useWikiStore.getState()
      const { resolveProjectLlmConfig } = await import("@/lib/llm-task-routing")
      llmState.setProjectLlmOverride(projectLlmOverride)
      llmState.setLlmConfig(resolveProjectLlmConfig(
        llmState.globalLlmConfig,
        llmState.providerConfigs,
        projectLlmOverride,
        llmState.customLlmPresets,
      ))
      const [projectOutputLang, globalOutputLang] = await Promise.all([
        loadOutputLanguage(proj.id),
        loadOutputLanguage(),
      ])
      useWikiStore.getState().setOutputLanguage(projectOutputLang ?? globalOutputLang ?? "auto")
      setSelectedFile(null)
      setFileTree([])
      setActiveView("wiki")
      useWikiStore.getState().setScheduledImportConfig({
        enabled: false,
        path: `${proj.path}/raw/sources`,
        interval: 60,
        lastScan: null,
      })
      // Bump data version so any cached graphs/views invalidate
      useWikiStore.getState().bumpDataVersion()
      await saveLastProject(proj)

      try {
        const config = await loadSourceWatchConfig(proj.id)
        if (!isCurrentProject(proj)) return
        useWikiStore.getState().setSourceWatchConfig(config)
      } catch (err) {
        console.error("Failed to load source watch config:", err)
        if (!isCurrentProject(proj)) return
        useWikiStore.getState().setSourceWatchConfig(DEFAULT_SOURCE_WATCH_CONFIG)
      }

      // Attach the read-only ingest view before source watchers can enqueue.
      // Opening a project never resumes or pauses the background worker.
      try {
        const { restoreQueue, setIngestWorkerLimit } = await import("@/lib/ingest-queue")
        await restoreQueue(proj.id, proj.path)
        // Align the persisted queue's workerLimit with the global General
        // setting on every project open / page refresh. Otherwise a limit
        // changed in another session (or before a project was attached) is
        // silently overridden by the snapshot's stale workerLimit. Send only
        // on mismatch to avoid writing a redundant command on every refresh.
        // Match setIngestWorkerLimit's clamp so a value above its cap does not
        // re-issue the same setLimit command on every refresh.
        const desired = Math.max(1, Math.min(8, Math.floor(
          useWikiStore.getState().generalConfig.ingestConcurrency,
        ) || 1))
        const { getViewedProjectId, getQueueSnapshot } = await import("@/lib/ingest-queue-view")
        if (getViewedProjectId() === proj.id && (getQueueSnapshot().workerLimit ?? 1) !== desired) {
          setIngestWorkerLimit(desired)
        }
      } catch (err) {
        console.error("Failed to restore ingest queue:", err)
      }
      // Same handshake for the dedup-merge view (shares the attached queue view).
      try {
        if (isCurrentProject(proj)) {
          const { restoreQueue: restoreDedupQueue } = await import("@/lib/dedup-queue")
          await restoreDedupQueue(proj.id, proj.path)
        }
      } catch (err) {
        console.error("Failed to restore dedup queue:", err)
      }
      // Start project source watch if enabled
      import("@/lib/project-file-sync").then(async ({
        startAllProjectFileSync,
        startProjectFileSync,
        stopAllProjectFileSync,
        stopProjectFileSync,
      }) => {
        const [configResult, allProjectsResult] = await Promise.allSettled([
          loadSourceWatchConfig(proj.id),
          loadSourceWatchAllProjects(),
        ])
        const config = configResult.status === "fulfilled"
          ? configResult.value
          : DEFAULT_SOURCE_WATCH_CONFIG
        const allProjects = allProjectsResult.status === "fulfilled"
          ? allProjectsResult.value
          : false
        if (configResult.status === "rejected") {
          console.error("Failed to load project source watch config:", configResult.reason)
        }
        if (allProjectsResult.status === "rejected") {
          console.error("Failed to load all-project source watch setting:", allProjectsResult.reason)
        }
        if (!isCurrentProject(proj)) return
        useWikiStore.getState().setSourceWatchConfig(config)
        useWikiStore.getState().setSourceWatchAllProjects(allProjects)
        if (config.enabled) {
          startProjectFileSync(proj, config).catch((err) =>
            console.error("Failed to start project file sync:", err)
          )
        } else {
          stopProjectFileSync().catch(() => {})
        }
        if (allProjects) {
          startAllProjectFileSync(proj)
        } else {
          stopAllProjectFileSync()
        }
      }).catch((err) => console.error("Failed to configure project file sync:", err))
      // Notify the clip bridge of the current project + all recent projects.
      // Go through the main service's same-origin proxy, not the bridge's own
      // port 19827, which remote deployments do not publish (the direct fetch
      // would hang forever as a pending request).
      fetch(apiUrl("/clips/project"), {
        method: "POST",
        headers: { "Content-Type": "application/json", ...authHeaders() },
        body: JSON.stringify({ path: proj.path }),
      }).catch(() => {})

      // Send all recent projects to the bridge for the extension project picker
      getRecentProjects().then((recents) => {
        const projects = recents.map((p) => ({ name: p.name, path: p.path }))
        fetch(apiUrl("/clips/projects"), {
          method: "POST",
          headers: { "Content-Type": "application/json", ...authHeaders() },
          body: JSON.stringify({ projects }),
        }).catch(() => {})
      }).catch(() => {})
      // Load lightweight chat preferences before first paint so the chat
      // controls reflect the user's saved tool toggles. The heavier per-
      // conversation history load is deferred below.
      try {
        const savedChatPreferences = await loadChatPreferences(proj.path)
        useChatStore.getState().setUseWebSearch(savedChatPreferences.useWebSearch)
        useChatStore.getState().setUseAnyTxtSearch(savedChatPreferences.useAnyTxtSearch)
        useChatStore.getState().setAgentMode(savedChatPreferences.agentMode)
        useChatStore.getState().setRetrievalMode(savedChatPreferences.retrievalMode)
        useChatStore.getState().setDisabledSkills(savedChatPreferences.disabledSkills)
      } catch {
        // ignore, start fresh
      }
      // Chat history must be hydrated before auto-save resumes. Otherwise the
      // empty store created by resetProjectState() can be persisted over
      // conversations.json before the deferred loader restores old chats.
      await hydrateProjectChatStore(proj)
    }, () => {
      // If project loading fails after resetProjectState() and before persisted
      // review/lint/chat state has been restored, do not leave auto-save armed
      // against a half-loaded project with empty stores.
      setProject(null)
      setFileTree([])
      setSelectedFile(null)
    })
    void hydrateScheduledImportAfterOpen(proj)
    // Heavy side-store hydration happens after the project shell is allowed
    // to render. Each write has a stale-project guard so a fast project switch
    // cannot apply old review/lint/chat state to the new project.
    void hydrateProjectSideStores(proj)
  }

  async function handleSelectRecent(proj: WikiProject) {
    try {
      const validated = await openProject(proj.path)
      await handleProjectOpened(validated)
    } catch (err) {
      await appDialog.alert({ message: `Failed to open project: ${err}` })
    }
  }

  async function handleOpenProject() {
    const selected = await open({
      directory: true,
      multiple: false,
      title: "Open Wiki Project",
    })
    if (!selected || typeof selected !== "string") return
    try {
      const proj = await openProject(selected)
      await handleProjectOpened(proj)
    } catch (err) {
      await appDialog.alert({ message: `Failed to open project: ${err}` })
    }
  }

  /** Import a `.llmwiki.zip` exported from Settings → Maintenance and open it. */
  async function handleImportProject() {
    const archive = await pickLocalFile(".zip,application/zip")
    if (!archive) return
    const destination = await open({
      directory: true,
      multiple: false,
      title: t("welcome.importDestinationTitle"),
    })
    if (!destination || typeof destination !== "string") return
    const name =
      archive.name
        .replace(/\.llmwiki\.zip$/i, "")
        .replace(/\.zip$/i, "")
        .trim() || "imported-project"
    try {
      const path = await uploadProjectArchive(archive, name, destination)
      const proj = await openProject(path)
      await handleProjectOpened(proj)
    } catch (err) {
      await appDialog.alert({
        message: `${t("welcome.importFailed")}: ${err}`,
      })
    }
  }

  async function handleSwitchProject() {
    import("@/lib/project-file-sync").then(({ stopAllProjectFileSync }) => {
      stopAllProjectFileSync()
    }).catch(() => {})
    // Stop scheduled import before switching projects
    import("@/lib/scheduled-import").then(({ stopScheduledImport }) => {
      stopScheduledImport()
    }).catch(() => {})

    // Save current project's scheduled import config before clearing
    const currentProject = useWikiStore.getState().project
    if (currentProject) {
      const currentConfig = useWikiStore.getState().scheduledImportConfig
      saveScheduledImportConfig(currentProject.path, currentConfig).catch(() => {})
    }

    // Flush outgoing project's review/lint/chat to disk and suspend auto-save
    // before reset empties the stores. resumeAutoSave() runs when the next
    // project opens via handleProjectOpened.
    const { flushAndSuspendAutoSave } = await import("@/lib/auto-save")
    await flushAndSuspendAutoSave()

    // Clear all per-project state BEFORE flipping back to the welcome screen
    // so old data cannot leak in via any async render pass.
    const { resetProjectState } = await import("@/lib/reset-project-state")
    await resetProjectState()
    setProject(null)
    setFileTree([])
    setSelectedFile(null)
  }

  if (gateStatus) {
    return <LoginGate status={gateStatus} onAuthenticated={handleAuthenticated} />
  }

  if (loading) {
    return (
      <div className="flex h-full items-center justify-center bg-background text-muted-foreground">
        Loading...
      </div>
    )
  }

  if (!project) {
    return (
      <>
        <WelcomeScreen
          onCreateProject={() => setShowCreateDialog(true)}
          onOpenProject={handleOpenProject}
          onImportProject={() => handleImportProject()}
          onSelectProject={handleSelectRecent}
        />
        <CreateProjectDialog
          open={showCreateDialog}
          onOpenChange={setShowCreateDialog}
          onCreated={handleProjectOpened}
        />
        <ServerFolderPickerDialog />
      </>
    )
  }

  return (
    <>
      <AppLayout onSwitchProject={handleSwitchProject} />
      <CreateProjectDialog
        open={showCreateDialog}
        onOpenChange={setShowCreateDialog}
        onCreated={handleProjectOpened}
      />
      <ServerFolderPickerDialog />
    </>
  )
}

export default App
