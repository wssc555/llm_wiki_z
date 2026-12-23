import { useCallback, useEffect, useMemo, useState, useSyncExternalStore } from "react"
import { useTranslation } from "react-i18next"
import { Button } from "@/components/ui/button"
import { Input } from "@/components/ui/input"
import { Label } from "@/components/ui/label"
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog"
import { useWikiStore } from "@/stores/wiki-store"
import type { EmbeddingModelSource, LocalEmbeddingModelId } from "@/stores/wiki-store"
import {
  clearAllEmbeddingData,
  embedAllPages,
  getEmbeddingCount,
  getLastEmbeddingError,
  getEmbeddingReindexState,
  getVectorIndexStale,
  legacyVectorRowCount,
  subscribeEmbeddingReindexState,
} from "@/lib/embedding"
import { testEmbeddingConnection, testEmbeddingFunction, type ProviderTestResult } from "@/lib/connection-tests"
import type { SettingsDraft, DraftSetter } from "../settings-types"
import { MAX_USER_CONCURRENCY, clampUserConcurrency } from "@/lib/concurrency-limits"
import {
  embeddingConfigFromDraft,
  getLocalModelSpec,
  LOCAL_EMBEDDING_MODEL_IDS,
  LOCAL_EMBEDDING_MODEL_SPECS,
} from "@/lib/embedding-config"
import {
  cancelEmbeddingModelDownload,
  fetchEmbeddingModelStatus,
  startEmbeddingModelDownload,
  type EmbeddingModelStatus,
  type LocalEmbeddingModelSpec,
} from "@/lib/embedding-models"
import {
  clearEmbeddingStale,
  getEmbeddingStaleState,
  subscribeEmbeddingStale,
} from "@/lib/embedding-stale"

interface Props {
  draft: SettingsDraft
  setDraft: DraftSetter
}

type TestState =
  | { kind: "idle" }
  | { kind: "running"; label: string }
  | { kind: "done"; result: ProviderTestResult }

const POLL_INTERVAL_MS = 1_500

function parsePositiveInteger(value: string): number | undefined {
  const trimmed = value.trim()
  if (trimmed === "") return undefined
  const n = Number(trimmed)
  if (!Number.isFinite(n) || n <= 0) return undefined
  return Math.floor(n)
}

const RESERVED_HEADER_NAMES = new Set([
  "authorization",
  "content-type",
  "host",
  "content-length",
  "x-goog-api-key",
])
const HTTP_HEADER_NAME_RE = /^[!#$%&'*+.^_`|~0-9A-Za-z-]+$/
const EMBEDDING_MODEL_SUGGESTIONS = [
  "text-embedding-3-small",
  "text-embedding-3-large",
  "gemini-embedding-001",
  "gemini-embedding-2",
  "text-embedding-004",
  "doubao-embedding-vision",
  "doubao-embedding-text-240715",
  "text-embedding-qwen3-embedding-0.6b",
  "nomic-embed-text",
  "mxbai-embed-large",
]

const LOCAL_MODEL_LABEL_KEYS: Record<LocalEmbeddingModelId, string> = {
  "nomic-embed-text": "settings.sections.embedding.localModelNomic",
  "bge-m3": "settings.sections.embedding.localModelBge",
  "embeddinggemma-2": "settings.sections.embedding.localModelGemma",
}

function headersToText(headers: Record<string, string>): string {
  return Object.entries(headers)
    .map(([k, v]) => `${k}: ${v}`)
    .join("\n")
}

function parseHeadersText(text: string): Record<string, string> {
  const out: Record<string, string> = {}
  for (const rawLine of text.split(/\r?\n/)) {
    const line = rawLine.trim()
    if (!line || line.startsWith("#")) continue
    const idx = line.indexOf(":")
    if (idx <= 0) continue
    const name = line.slice(0, idx).trim()
    const value = line.slice(idx + 1).trim()
    if (!name || !value || !HTTP_HEADER_NAME_RE.test(name) || RESERVED_HEADER_NAMES.has(name.toLowerCase())) continue
    out[name] = value
  }
  return out
}

export function EmbeddingSection({ draft, setDraft }: Props) {
  const { t } = useTranslation()
  const project = useWikiStore((s) => s.project)

  const [chunkCount, setChunkCount] = useState<number | null>(null)
  const [legacyCount, setLegacyCount] = useState<number>(0)
  const [lastError, setLastError] = useState<string | null>(null)
  const sharedReindex = useSyncExternalStore(
    subscribeEmbeddingReindexState,
    getEmbeddingReindexState,
  )
  const reindex = "projectPath" in sharedReindex
    && project
    && sharedReindex.projectPath === project.path.replace(/\\/g, "/")
    ? sharedReindex
    : { kind: "idle" as const }
  const [testState, setTestState] = useState<TestState>({ kind: "idle" })
  const [legacyDropped, setLegacyDropped] = useState(false)
  const [headersText, setHeadersText] = useState<string>(() => headersToText(draft.embeddingExtraHeaders ?? {}))

  // ── Local model download status ──────────────────────────────────────
  const [modelStatuses, setModelStatuses] = useState<EmbeddingModelStatus[]>([])
  const [statusError, setStatusError] = useState("")

  const staleState = useSyncExternalStore(subscribeEmbeddingStale, getEmbeddingStaleState)
  // Server-derived staleness (config fingerprint vs stored vector table) —
  // covers the restart case the in-memory flag cannot (design §6.3).
  const [serverStale, setServerStale] = useState(false)
  const normalizedProjectPath = project ? project.path.replace(/\\/g, "/") : null
  const showStaleWarning = (staleState.stale || serverStale)
    && (!staleState.projectPath || !normalizedProjectPath || staleState.projectPath === normalizedProjectPath)

  // ── Confirmation dialogs ─────────────────────────────────────────────
  const [confirmReindexOpen, setConfirmReindexOpen] = useState(false)
  const [confirmClearOpen, setConfirmClearOpen] = useState(false)

  const refreshStatus = useCallback(async () => {
    try {
      const next = await fetchEmbeddingModelStatus()
      setModelStatuses(next)
      setStatusError("")
      return next
    } catch (err) {
      setStatusError(err instanceof Error ? err.message : String(err))
      return []
    }
  }, [])

  // Poll sequentially so a delayed response cannot overwrite a newer status.
  useEffect(() => {
    let cancelled = false
    const tick = async () => {
      if (cancelled) return
      await refreshStatus()
      if (!cancelled) window.setTimeout(() => void tick(), POLL_INTERVAL_MS)
    }
    void tick()
    return () => {
      cancelled = true
    }
  }, [refreshStatus])

  const refreshStats = useCallback(async () => {
    if (!project) return
    try {
      const [chunks, legacy, stale] = await Promise.all([
        getEmbeddingCount(project.path),
        legacyVectorRowCount(project.path),
        getVectorIndexStale(project.path),
      ])
      setChunkCount(chunks)
      setLegacyCount(legacy)
      setServerStale(stale)
    } catch {
      setChunkCount(null)
    }
    setLastError(getLastEmbeddingError())
  }, [project])

  useEffect(() => {
    void refreshStats()
  }, [refreshStats])

  const draftConfig = useMemo(() => embeddingConfigFromDraft(draft), [draft])

  const handleReindexConfirmed = useCallback(async () => {
    setConfirmReindexOpen(false)
    if (!project) return
    clearEmbeddingStale()
    try {
      await embedAllPages(
        project.path,
        draftConfig,
        undefined,
        { clearExisting: true },
      )
      await refreshStats()
      clearEmbeddingStale()
    } catch {
      await refreshStats()
    }
  }, [project, draftConfig, refreshStats])

  const handleClearAllConfirmed = useCallback(async () => {
    setConfirmClearOpen(false)
    if (!project) return
    try {
      await clearAllEmbeddingData(project.path)
      clearEmbeddingStale()
    } catch (err) {
      console.warn("[Embedding] clear all data failed:", err)
    }
    await refreshStats()
    setLegacyCount(0)
    setLegacyDropped(true)
  }, [project, refreshStats])

  const handleDropLegacy = useCallback(async () => {
    if (!project) return
    await clearAllEmbeddingData(project.path).catch(() => {})
    setLegacyCount(0)
    setLegacyDropped(true)
  }, [project])

  const localModel = draft.embeddingLocalModel
  const localSource = draft.embeddingModelSource
  const currentStatus = useMemo(
    () => modelStatuses.find((item) => item.id === localModel) ?? null,
    [modelStatuses, localModel],
  )
  const localSpec: LocalEmbeddingModelSpec = currentStatus?.spec
    ?? LOCAL_EMBEDDING_MODEL_SPECS[localModel]
    ?? getLocalModelSpec(localModel)
  const dimensionOptions = useMemo(() => {
    const options = (localSpec as LocalEmbeddingModelSpec).dimensionOptions ?? [localSpec.nativeDim]
    return [...options].sort((a, b) => a - b)
  }, [localSpec])
  const isDownloading = Boolean(currentStatus?.downloading)
  const downloadTask = currentStatus?.download ?? null

  const handleDownload = useCallback(async () => {
    setStatusError("")
    try {
      await startEmbeddingModelDownload(localModel, localSource)
      await refreshStatus()
    } catch (err) {
      setStatusError(err instanceof Error ? err.message : String(err))
    }
  }, [localModel, localSource, refreshStatus])

  const handleCancelDownload = useCallback(async () => {
    try {
      await cancelEmbeddingModelDownload(localModel)
      await refreshStatus()
    } catch (err) {
      setStatusError(err instanceof Error ? err.message : String(err))
    }
  }, [localModel, refreshStatus])

  const handleSelectModel = useCallback((modelId: LocalEmbeddingModelId) => {
    const spec = modelStatuses.find((item) => item.id === modelId)?.spec
      ?? LOCAL_EMBEDDING_MODEL_SPECS[modelId]
    setDraft("embeddingLocalModel", modelId)
    setDraft("embeddingLocalDimension", spec.nativeDim)
    setTestState({ kind: "idle" })
  }, [modelStatuses, setDraft])

  async function runEmbeddingTest(kind: "connection" | "function") {
    setTestState({
      kind: "running",
      label: kind === "connection"
        ? t("settings.sections.embedding.testingConnection")
        : t("settings.sections.embedding.testingFunction"),
    })
    const result = kind === "connection"
      ? await testEmbeddingConnection(draftConfig)
      : await testEmbeddingFunction(draftConfig)
    setTestState({ kind: "done", result })
    setLastError(getLastEmbeddingError())
  }

  const showLegacyMigration =
    legacyCount > 0 && (chunkCount === null || chunkCount === 0)
  const isLocal = draft.embeddingMode === "local"
  const actionsDisabled =
    !project || !draft.embeddingEnabled || reindex.kind === "running"

  const renderProviderTests = () => (
    <div className="space-y-3 rounded-md border p-3">
      <div>
        <div className="text-sm font-medium">
          {t("settings.sections.embedding.providerTests")}
        </div>
        <p className="mt-1 text-xs text-muted-foreground">
          {isLocal
            ? t("settings.sections.embedding.providerTestsHintLocal")
            : t("settings.sections.embedding.providerTestsHint")}
        </p>
      </div>
      <div className="flex flex-wrap gap-2">
        <Button
          variant="outline"
          size="sm"
          onClick={() => void runEmbeddingTest("connection")}
          disabled={testState.kind === "running"}
        >
          {t("settings.sections.embedding.testConnection")}
        </Button>
        <Button
          variant="outline"
          size="sm"
          onClick={() => void runEmbeddingTest("function")}
          disabled={testState.kind === "running"}
        >
          {t("settings.sections.embedding.testFunction")}
        </Button>
      </div>
      {testState.kind === "running" && (
        <p className="text-xs text-muted-foreground">{testState.label}</p>
      )}
      {testState.kind === "done" && (
        <div
          className={`rounded-md border px-3 py-2 text-xs ${
            testState.result.ok
              ? "border-emerald-500/40 bg-emerald-500/5 text-emerald-700 dark:text-emerald-400"
              : "border-destructive/40 bg-destructive/5 text-destructive"
          }`}
        >
          {testState.result.message}
        </div>
      )}
    </div>
  )

  const renderChunkingPanel = () => (
    <div className="space-y-3 rounded-md border p-3">
      <div className="text-sm font-medium">
        {t("settings.sections.embedding.chunking")}
      </div>

      <div className="space-y-2">
        <Label>{t("settings.sections.embedding.maxChunkChars")}</Label>
        <Input
          type="number"
          min={200}
          step={100}
          value={draft.embeddingMaxChunkChars ?? ""}
          onChange={(e) => {
            const v = e.target.value.trim()
            setDraft(
              "embeddingMaxChunkChars",
              v === "" ? undefined : Number(v),
            )
          }}
          placeholder="1000"
        />
        <p className="text-xs text-muted-foreground">
          {t("settings.sections.embedding.maxChunkCharsHint")}
        </p>
      </div>

      <div className="space-y-2">
        <Label>{t("settings.sections.embedding.overlapChunkChars")}</Label>
        <Input
          type="number"
          min={0}
          step={50}
          value={draft.embeddingOverlapChunkChars ?? ""}
          onChange={(e) => {
            const v = e.target.value.trim()
            setDraft(
              "embeddingOverlapChunkChars",
              v === "" ? undefined : Number(v),
            )
          }}
          placeholder="200"
        />
        <p className="text-xs text-muted-foreground">
          {t("settings.sections.embedding.overlapChunkCharsHint")}
        </p>
      </div>

      <div className="grid gap-3 sm:grid-cols-2">
        <div className="space-y-2">
          <Label>{t("settings.sections.embedding.concurrency")}</Label>
          <Input
            type="number"
            min={1}
            max={MAX_USER_CONCURRENCY}
            step={1}
            value={draft.embeddingConcurrency}
            onChange={(e) => setDraft(
              "embeddingConcurrency",
              clampUserConcurrency(Number(e.target.value) || 1),
            )}
          />
          <p className="text-xs text-muted-foreground">
            {t("settings.sections.embedding.concurrencyHint")}
          </p>
        </div>
        <div className="space-y-2">
          <Label>{t("settings.sections.embedding.batchSize")}</Label>
          <Input
            type="number"
            min={1}
            max={64}
            step={1}
            value={draft.embeddingBatchSize}
            onChange={(e) => setDraft(
              "embeddingBatchSize",
              Math.max(1, Math.min(64, Number(e.target.value) || 1)),
            )}
          />
          <p className="text-xs text-muted-foreground">
            {t("settings.sections.embedding.batchSizeHint")}
          </p>
        </div>
      </div>
    </div>
  )

  return (
    <div className="space-y-6">
      <div>
        <h2 className="text-xl font-semibold">{t("settings.sections.embedding.title")}</h2>
        <p className="mt-1 text-sm text-muted-foreground">
          {t("settings.sections.embedding.description")}
        </p>
      </div>

      <div className="flex items-center justify-between rounded-md border p-3">
        <div>
          <div className="text-sm font-medium">{t("settings.sections.embedding.enableLabel")}</div>
          <div className="text-xs text-muted-foreground">
            {t("settings.sections.embedding.enableHint")}
          </div>
        </div>
        <button
          type="button"
          onClick={() => setDraft("embeddingEnabled", !draft.embeddingEnabled)}
          className={`relative inline-flex h-5 w-9 items-center rounded-full transition-colors ${
            draft.embeddingEnabled ? "bg-primary" : "bg-muted"
          }`}
        >
          <span
            className={`inline-block h-3.5 w-3.5 rounded-full bg-white transition-transform ${
              draft.embeddingEnabled ? "translate-x-4.5" : "translate-x-0.5"
            }`}
          />
        </button>
      </div>

      {/* ── Mode: local vs cloud ─────────────────────────────────────── */}
      <div className="space-y-2">
        <Label>{t("settings.sections.embedding.modeLabel")}</Label>
        <div className="space-y-1 pl-1">
          <label className="flex items-start gap-2">
            <input
              type="radio"
              name="embedding-mode"
              checked={isLocal}
              onChange={() => {
                setDraft("embeddingMode", "local")
                setTestState({ kind: "idle" })
              }}
              className="mt-1 h-4 w-4"
            />
            <span>
              <span className="block text-sm">{t("settings.sections.embedding.modeLocal")}</span>
              <span className="block text-xs text-muted-foreground">
                {t("settings.sections.embedding.modeLocalHint")}
              </span>
            </span>
          </label>
          <label className="flex items-start gap-2">
            <input
              type="radio"
              name="embedding-mode"
              checked={!isLocal}
              onChange={() => {
                setDraft("embeddingMode", "cloud")
                setTestState({ kind: "idle" })
              }}
              className="mt-1 h-4 w-4"
            />
            <span>
              <span className="block text-sm">{t("settings.sections.embedding.modeCloud")}</span>
              <span className="block text-xs text-muted-foreground">
                {t("settings.sections.embedding.modeCloudHint")}
              </span>
            </span>
          </label>
        </div>
      </div>

      {/* ── Local branch ─────────────────────────────────────────────── */}
      {isLocal && (
        <div className="space-y-4">
          {draft.embeddingEnabled && currentStatus && !currentStatus.modelsReady && !isDownloading && (
            <p className="rounded-md border border-amber-500/30 bg-amber-500/10 px-3 py-2 text-xs text-amber-800 dark:text-amber-200">
              {t("settings.sections.embedding.modelNotReadyHint")}
            </p>
          )}

          <div className="space-y-2">
            <Label>{t("settings.sections.embedding.localModelsLabel")}</Label>
            <div className="space-y-2">
              {LOCAL_EMBEDDING_MODEL_IDS.map((modelId) => {
                const status = modelStatuses.find((entry) => entry.id === modelId)
                const spec = status?.spec ?? LOCAL_EMBEDDING_MODEL_SPECS[modelId]
                const selected = localModel === modelId
                return (
                  <label
                    key={modelId}
                    className={`flex cursor-pointer items-start gap-2 rounded-md border p-2 transition-colors ${
                      selected ? "border-primary/60 bg-accent/40" : "border-transparent hover:bg-accent/20"
                    }`}
                  >
                    <input
                      type="radio"
                      name="embedding-local-model"
                      checked={selected}
                      onChange={() => handleSelectModel(modelId)}
                      className="mt-1 h-4 w-4"
                    />
                    <span className="min-w-0 flex-1">
                      <span className="flex flex-wrap items-center gap-2 text-sm font-medium">
                        {t(LOCAL_MODEL_LABEL_KEYS[modelId], { defaultValue: spec.label })}
                        <span className="text-xs font-normal text-muted-foreground">
                          {spec.nativeDim}d · ~{spec.approxSizeMb}MB
                        </span>
                        {status?.modelsReady || status?.installed ? (
                          <span className="rounded-full bg-green-500/15 px-2 py-0.5 text-[11px] text-green-600 dark:text-green-400">
                            {t("settings.sections.embedding.modelReady")}
                          </span>
                        ) : status?.downloading ? (
                          <span className="rounded-full bg-amber-500/15 px-2 py-0.5 text-[11px] text-amber-600 dark:text-amber-400">
                            {t("settings.sections.embedding.modelDownloading")}
                          </span>
                        ) : (
                          <span className="rounded-full bg-amber-500/15 px-2 py-0.5 text-[11px] text-amber-600 dark:text-amber-400">
                            {t("settings.sections.embedding.modelMissing")}
                          </span>
                        )}
                      </span>
                      <span className="mt-0.5 block text-xs text-muted-foreground">
                        {t(`settings.sections.embedding.localModelHint_${modelId}`, {
                          defaultValue: spec.description,
                        })}
                      </span>
                    </span>
                  </label>
                )
              })}
            </div>
          </div>

          {statusError && (
            <p className="rounded-md border border-red-500/30 bg-red-500/10 px-3 py-2 text-xs text-red-600 dark:text-red-400">
              {statusError}
            </p>
          )}

          <div className="space-y-2 rounded-md border p-3">
            <div className="flex flex-wrap items-center gap-3">
              <span className="text-sm">
                {t("settings.sections.embedding.modelStatusLabel")}:{" "}
                {isDownloading ? (
                  <span className="text-amber-600 dark:text-amber-400">
                    {t("settings.sections.embedding.modelDownloading")}
                  </span>
                ) : currentStatus?.modelsReady ? (
                  <span className="text-green-600 dark:text-green-400">
                    {t("settings.sections.embedding.modelReady")}
                  </span>
                ) : (
                  <span className="text-muted-foreground">
                    {t("settings.sections.embedding.modelMissing")}
                  </span>
                )}
              </span>
              {isDownloading ? (
                <Button variant="outline" size="sm" onClick={() => void handleCancelDownload()}>
                  {t("settings.sections.embedding.modelCancel")}
                </Button>
              ) : (
                <Button variant="outline" size="sm" onClick={() => void handleDownload()}>
                  {t("settings.sections.embedding.modelDownload")}
                </Button>
              )}
            </div>
            {isDownloading && (
              <div className="space-y-1">
                <div className="h-2 w-full overflow-hidden rounded-full bg-muted">
                  <div
                    className="h-full rounded-full bg-primary transition-[width]"
                    style={{ width: `${Math.max(2, downloadTask?.percent ?? 0)}%` }}
                  />
                </div>
                <p className="text-xs text-muted-foreground">
                  {downloadTask?.percent ?? 0}% {downloadTask?.message ? `· ${downloadTask.message}` : ""}
                </p>
              </div>
            )}
            {!isDownloading && downloadTask?.state === "failed" && downloadTask.error && (
              <p className="text-xs text-red-600 dark:text-red-400">{downloadTask.error}</p>
            )}
            {!isDownloading && downloadTask?.state === "cancelled" && (
              <p className="text-xs text-muted-foreground">
                {downloadTask.error || t("settings.sections.embedding.modelCancelled")}
              </p>
            )}
          </div>

          <div className="space-y-2">
            <Label>{t("settings.sections.embedding.downloadSource")}</Label>
            <div className="space-y-1 pl-1">
              {(["cn-mirror", "official"] as EmbeddingModelSource[]).map((source) => (
                <label key={source} className="flex items-center gap-2">
                  <input
                    type="radio"
                    name="embedding-model-source"
                    checked={localSource === source}
                    onChange={() => setDraft("embeddingModelSource", source)}
                    className="h-4 w-4"
                  />
                  <span className="text-sm">
                    {source === "cn-mirror"
                      ? t("settings.sections.embedding.downloadSourceCnMirror")
                      : t("settings.sections.embedding.downloadSourceOfficial")}
                  </span>
                </label>
              ))}
            </div>
            <p className="text-xs text-muted-foreground">
              {t("settings.sections.embedding.downloadSourceHint")}
            </p>
            <div className="space-y-1 text-xs text-muted-foreground">
              <p>
                {t(
                  `settings.sections.pdfEngine.${
                    localSource === "cn-mirror" ? "modelSourceMirror" : "modelSourceOfficial"
                  }`,
                  { param: localSpec.repoId },
                )}{" "}
                <a
                  className="break-all text-primary underline underline-offset-2"
                  href={localSource === "cn-mirror" ? localSpec.mirrorUrl : localSpec.repoUrl}
                  target="_blank"
                  rel="noreferrer"
                >
                  {localSource === "cn-mirror" ? localSpec.mirrorUrl : localSpec.repoUrl}
                </a>
              </p>
              <p>
                {t("settings.sections.pdfEngine.modelSourceOfficial", { param: localSpec.repoId })}{" "}
                <a
                  className="break-all text-primary underline underline-offset-2"
                  href={localSpec.repoUrl}
                  target="_blank"
                  rel="noreferrer"
                >
                  {localSpec.repoUrl}
                </a>
              </p>
            </div>
          </div>

          <div className="space-y-3 rounded-md border p-3">
            <div className="space-y-2">
              <Label>{t("settings.sections.embedding.dimension")}</Label>
              <select
                className="w-full rounded-md border bg-background px-3 py-2 text-sm"
                value={draft.embeddingLocalDimension}
                onChange={(e) => setDraft("embeddingLocalDimension", Number(e.target.value))}
              >
                {dimensionOptions.map((dim) => (
                  <option key={dim} value={dim}>
                    {dim}
                  </option>
                ))}
              </select>
              <p className="text-xs text-muted-foreground">
                {t("settings.sections.embedding.dimensionHint")}
              </p>
            </div>
            <p className="text-xs text-muted-foreground">
              {t("settings.sections.embedding.modelSpecs", {
                maxTokens: String(localSpec.maxChunkTokens),
                size: String(localSpec.approxSizeMb),
                license: localSpec.license,
              })}
            </p>
          </div>

          {renderChunkingPanel()}
          {renderProviderTests()}
        </div>
      )}

      {/* ── Cloud branch (existing form, unchanged) ──────────────────── */}
      {!isLocal && draft.embeddingEnabled && (
        <>
          <div className="space-y-2">
            <Label>{t("settings.sections.embedding.endpoint")}</Label>
            <Input
              value={draft.embeddingEndpoint}
              onChange={(e) => setDraft("embeddingEndpoint", e.target.value)}
              placeholder="http://127.0.0.1:1234/v1/embeddings"
            />
            <p className="text-xs text-muted-foreground">
              {t("settings.sections.embedding.endpointHint")}
            </p>
          </div>

          <div className="space-y-2">
            <Label>{t("settings.sections.embedding.apiKey")}</Label>
            <Input
              type="password"
              value={draft.embeddingApiKey}
              onChange={(e) => setDraft("embeddingApiKey", e.target.value)}
              placeholder={t("settings.sections.embedding.apiKeyPlaceholder")}
            />
          </div>

          <div className="space-y-2">
            <Label>{t("settings.sections.embedding.model")}</Label>
            <Input
              value={draft.embeddingModel}
              onChange={(e) => setDraft("embeddingModel", e.target.value)}
              list="embedding-model-suggestions"
              placeholder="e.g. text-embedding-qwen3-embedding-0.6b or gemini-embedding-001"
            />
            <datalist id="embedding-model-suggestions">
              {EMBEDDING_MODEL_SUGGESTIONS.map((model) => (
                <option key={model} value={model} />
              ))}
            </datalist>
            <p className="text-xs text-muted-foreground">
              {t("settings.sections.embedding.modelHint")}
            </p>
          </div>

          <div className="space-y-2">
            <Label>{t("settings.sections.embedding.outputDimensionality")}</Label>
            <Input
              type="number"
              min={1}
              step={1}
              value={draft.embeddingOutputDimensionality ?? ""}
              onChange={(e) => {
                setDraft("embeddingOutputDimensionality", parsePositiveInteger(e.target.value))
              }}
              placeholder="768"
            />
            <p className="text-xs text-muted-foreground">
              {t("settings.sections.embedding.outputDimensionalityHint")}
            </p>
          </div>

          <div className="space-y-2">
            <Label>{t("settings.sections.embedding.extraHeaders")}</Label>
            <textarea
              value={headersText}
              onChange={(e) => {
                const text = e.target.value
                setHeadersText(text)
                setDraft("embeddingExtraHeaders", parseHeadersText(text))
              }}
              placeholder={"X-Model-Provider-Id: siliconflow\nX-Custom-Header: value"}
              rows={3}
              className="flex w-full rounded-md border border-input bg-transparent px-3 py-2 font-mono text-sm shadow-sm placeholder:text-muted-foreground focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring disabled:cursor-not-allowed disabled:opacity-50"
            />
            <p className="text-xs text-muted-foreground">
              {t("settings.sections.embedding.extraHeadersHint")}
            </p>
          </div>

          {renderChunkingPanel()}
          {renderProviderTests()}
        </>
      )}

      {/* ── Stale-index warning + operations ─────────────────────────── */}
      {showStaleWarning && (
        <div className="flex flex-wrap items-center justify-between gap-2 rounded-md border border-amber-500/30 bg-amber-500/10 px-3 py-2">
          <span className="text-xs text-amber-800 dark:text-amber-200">
            {t("settings.sections.embedding.staleWarning")}
          </span>
          <Button
            variant="outline"
            size="sm"
            disabled={actionsDisabled}
            onClick={() => setConfirmReindexOpen(true)}
          >
            {t("settings.sections.embedding.staleRebuild")}
          </Button>
        </div>
      )}

      {showLegacyMigration && (
        <div className="space-y-2 rounded-md border border-destructive/40 bg-destructive/5 p-3">
          <div className="text-sm font-medium text-destructive">
            {t("settings.sections.embedding.legacyPromptTitle")}
          </div>
          <p className="text-xs text-muted-foreground">
            {t("settings.sections.embedding.legacyPromptBody", { count: legacyCount })}
          </p>
        </div>
      )}

      <div className="space-y-3 rounded-md border p-3">
        <div className="text-sm font-medium">
          {t("settings.sections.embedding.statsHeading")}
        </div>
        <p className="text-xs text-muted-foreground">
          {t("settings.sections.embedding.chunkCount", { count: chunkCount ?? 0 })}
        </p>

        <div className="flex flex-wrap items-center gap-2">
          <Button
            variant="outline"
            size="sm"
            onClick={() => setConfirmReindexOpen(true)}
            disabled={actionsDisabled}
          >
            {reindex.kind === "running"
              ? t("settings.sections.embedding.reindexing", {
                  done: reindex.done,
                  total: reindex.total,
                })
              : t("settings.sections.embedding.reindexAll")}
          </Button>
          <Button
            variant="outline"
            size="sm"
            onClick={() => setConfirmClearOpen(true)}
            disabled={actionsDisabled}
          >
            {t("settings.sections.embedding.clearAllData")}
          </Button>

          {legacyCount > 0 && (
            <Button
              variant="outline"
              size="sm"
              onClick={() => void handleDropLegacy()}
              disabled={!project}
            >
              {t("settings.sections.embedding.dropLegacy")}
            </Button>
          )}
        </div>

        {reindex.kind === "done" && (
          <p className="text-xs text-muted-foreground">
            {t("settings.sections.embedding.reindexDone", { count: reindex.count })}
          </p>
        )}

        {reindex.kind === "error" && (
          <p className="text-xs text-destructive">
            {t("settings.sections.embedding.reindexError", { message: reindex.message })}
          </p>
        )}

        {legacyDropped && (
          <p className="text-xs text-muted-foreground">
            {t("settings.sections.embedding.dropLegacyDone")}
          </p>
        )}

        {lastError && (
          <div className="space-y-1">
            <div className="text-xs font-medium">
              {t("settings.sections.embedding.lastErrorHeading")}
            </div>
            <pre className="max-h-32 overflow-auto rounded bg-muted/50 p-2 text-[11px] leading-snug text-muted-foreground">
              {lastError}
            </pre>
          </div>
        )}
      </div>

      {/* ── Rebuild confirmation ─────────────────────────────────────── */}
      <Dialog open={confirmReindexOpen} onOpenChange={setConfirmReindexOpen}>
        <DialogContent className="sm:max-w-md">
          <DialogHeader>
            <DialogTitle>{t("settings.sections.embedding.rebuildConfirmTitle")}</DialogTitle>
            <DialogDescription>{t("settings.sections.embedding.rebuildConfirmBody")}</DialogDescription>
          </DialogHeader>
          <DialogFooter>
            <Button variant="outline" onClick={() => setConfirmReindexOpen(false)}>
              {t("common.cancel")}
            </Button>
            <Button onClick={() => void handleReindexConfirmed()}>
              {t("settings.sections.embedding.rebuildConfirmImmediate")}
            </Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>

      {/* ── Clear-all-data confirmation ──────────────────────────────── */}
      <Dialog open={confirmClearOpen} onOpenChange={setConfirmClearOpen}>
        <DialogContent className="sm:max-w-md">
          <DialogHeader>
            <DialogTitle>{t("settings.sections.embedding.clearAllConfirmTitle")}</DialogTitle>
            <DialogDescription>{t("settings.sections.embedding.clearAllConfirmBody")}</DialogDescription>
          </DialogHeader>
          <DialogFooter>
            <Button variant="outline" onClick={() => setConfirmClearOpen(false)}>
              {t("common.cancel")}
            </Button>
            <Button variant="destructive" onClick={() => void handleClearAllConfirmed()}>
              {t("settings.sections.embedding.clearAllData")}
            </Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>
    </div>
  )
}
