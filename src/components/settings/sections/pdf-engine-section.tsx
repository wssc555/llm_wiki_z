import { useCallback, useEffect, useMemo, useState } from "react"
import { useTranslation } from "react-i18next"
import { Input } from "@/components/ui/input"
import { Label } from "@/components/ui/label"
import { Button } from "@/components/ui/button"
import type { SettingsDraft, DraftSetter } from "../settings-types"
import type {
  MineruLocalBackend,
  MineruModelVersion,
  MineruParseMethod,
  PdfEngineId,
  PdfmuxQuality,
} from "@/stores/wiki-store"
import { testMineruConnection } from "@/lib/mineru"
import {
  cancelPdfModelDownload,
  fetchPdfEngineStatus,
  startPdfModelDownload,
  type PdfEngineStatus,
} from "@/lib/pdf-engine-status"

interface Props {
  draft: SettingsDraft
  setDraft: DraftSetter
}

type TestState = "idle" | "running" | "success" | "failed"

/** Every engine the app can drive, in display order. */
const ENGINES: { id: PdfEngineId; labelKey: string; hintKey: string }[] = [
  { id: "pdfium", labelKey: "enginePdfium", hintKey: "enginePdfiumHint" },
  { id: "mineru", labelKey: "engineMineru", hintKey: "engineMineruHint" },
  { id: "docling", labelKey: "engineDocling", hintKey: "engineDoclingHint" },
  { id: "marker", labelKey: "engineMarker", hintKey: "engineMarkerHint" },
  { id: "paddleocr", labelKey: "enginePaddleocr", hintKey: "enginePaddleocrHint" },
  { id: "pymupdf", labelKey: "enginePymupdf", hintKey: "enginePymupdfHint" },
  { id: "pdfmux", labelKey: "enginePdfmux", hintKey: "enginePdfmuxHint" },
]

/** Engines whose weights are downloaded on demand. */
const MODEL_ENGINES = new Set<PdfEngineId>(["docling", "marker", "paddleocr", "pdfmux"])

const POLL_INTERVAL_MS = 1_500

export function PdfEngineSection({ draft, setDraft }: Props) {
  const { t } = useTranslation()
  const [testState, setTestState] = useState<TestState>("idle")
  const [testError, setTestError] = useState("")
  const [statuses, setStatuses] = useState<PdfEngineStatus[]>([])
  const [statusError, setStatusError] = useState("")

  const engine = draft.pdfEngine

  const refreshStatus = useCallback(async () => {
    try {
      const next = await fetchPdfEngineStatus()
      setStatuses(next)
      setStatusError("")
      return next
    } catch (err) {
      setStatusError(err instanceof Error ? err.message : String(err))
      return []
    }
  }, [])

  // Poll sequentially so a download started after mount also receives
  // progress updates and a delayed response cannot overwrite a newer one.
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

  const currentStatus = useMemo(
    () => statuses.find((item) => item.id === engine) ?? null,
    [statuses, engine],
  )

  const handleDownload = useCallback(async () => {
    setStatusError("")
    try {
      await startPdfModelDownload(engine, draft.pdfModelSource)
      await refreshStatus()
    } catch (err) {
      setStatusError(err instanceof Error ? err.message : String(err))
    }
  }, [engine, draft.pdfModelSource, refreshStatus])

  const handleCancelDownload = useCallback(async () => {
    try {
      await cancelPdfModelDownload(engine)
      await refreshStatus()
    } catch (err) {
      setStatusError(err instanceof Error ? err.message : String(err))
    }
  }, [engine, refreshStatus])

  const handleTest = async () => {
    if (draft.mineruBackend === "cloud" && !draft.mineruToken.trim()) return
    setTestState("running")
    setTestError("")
    try {
      await testMineruConnection(draft.mineruToken.trim(), {
        backend: draft.mineruBackend,
        localEndpoint: draft.mineruLocalEndpoint,
        localToken: draft.mineruLocalToken.trim(),
      })
      setTestState("success")
    } catch (err) {
      setTestState("failed")
      setTestError(err instanceof Error ? err.message : String(err))
    }
  }

  const downloadTask = currentStatus?.download ?? null
  const isDownloading = Boolean(currentStatus?.downloading)

  return (
    <div className="space-y-6">
      <div>
        <h2 className="text-xl font-semibold">
          {t("settings.sections.pdfEngine.title", { defaultValue: "PDF 解析引擎" })}
        </h2>
        <p className="text-sm text-muted-foreground mt-1">
          {t("settings.sections.pdfEngine.description", {
            defaultValue:
              "选择用于解析 PDF 的引擎。默认使用内置 pdfium，无需任何配置；其他引擎可获得更好的表格、公式与复杂版面还原。",
          })}
        </p>
        {engine === "mineru" && (
          <p className="mt-2 rounded-md border border-amber-500/30 bg-amber-500/10 px-3 py-2 text-xs text-amber-800 dark:text-amber-200">
            {t("settings.sections.mineru.privacyNotice", {
              defaultValue:
                "启用后，PDF 内容会上传到 MinerU 云端进行解析。除非接受这一点，请勿用于敏感文档。",
            })}
          </p>
        )}
      </div>

      {/* ── Engine selection ─────────────────────────────────────────── */}
      <div className="space-y-2">
        <Label>{t("settings.sections.pdfEngine.engineLabel", { defaultValue: "解析引擎" })}</Label>
        <div className="space-y-2">
          {ENGINES.map((item) => {
            const status = statuses.find((entry) => entry.id === item.id)
            const selected = engine === item.id
            return (
              <label
                key={item.id}
                className={`flex cursor-pointer items-start gap-2 rounded-md border p-2 transition-colors ${
                  selected ? "border-primary/60 bg-accent/40" : "border-transparent hover:bg-accent/20"
                }`}
              >
                <input
                  type="radio"
                  name="pdf-engine"
                  checked={selected}
                  onChange={() => {
                    setDraft("pdfEngine", item.id)
                    setTestState("idle")
                  }}
                  className="mt-1 h-4 w-4"
                />
                <span className="min-w-0 flex-1">
                  <span className="flex flex-wrap items-center gap-2 text-sm font-medium">
                    {t(`settings.sections.pdfEngine.${item.labelKey}`, { defaultValue: item.id })}
                    {status && !status.available && (
                      <span className="rounded-full bg-red-500/15 px-2 py-0.5 text-[11px] text-red-600 dark:text-red-400">
                        {t("settings.sections.pdfEngine.notInstalled", { defaultValue: "未安装" })}
                      </span>
                    )}
                    {status?.requiresModels && status.modelsReady && (
                      <span className="rounded-full bg-green-500/15 px-2 py-0.5 text-[11px] text-green-600 dark:text-green-400">
                        {t("settings.sections.pdfEngine.modelReady", { defaultValue: "模型已就绪" })}
                      </span>
                    )}
                    {status?.requiresModels && !status.modelsReady && !status.downloading && (
                      <span className="rounded-full bg-amber-500/15 px-2 py-0.5 text-[11px] text-amber-600 dark:text-amber-400">
                        {t("settings.sections.pdfEngine.modelMissing", { defaultValue: "未下载模型" })}
                      </span>
                    )}
                  </span>
                  <span className="mt-0.5 block text-xs text-muted-foreground">
                    {t(`settings.sections.pdfEngine.${item.hintKey}`, { defaultValue: "" })}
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

      {/* ── Engine specific panels ───────────────────────────────────── */}
      {engine === "pdfium" && (
        <p className="rounded-md bg-muted/50 px-3 py-2 text-xs text-muted-foreground">
          {t("settings.sections.pdfEngine.pdfiumNote", {
            defaultValue:
              "内置 pdfium 引擎随应用一起分发，无需安装任何依赖，也不需要下载模型。",
          })}
        </p>
      )}

      {engine === "mineru" && (
        <div className="space-y-4 pl-1">
          <div className="space-y-2">
            <Label>{t("settings.sections.mineru.backend", { defaultValue: "Backend" })}</Label>
            <div className="space-y-1 pl-1">
              <label className="flex items-center gap-2">
                <input
                  type="radio"
                  checked={draft.mineruBackend === "cloud"}
                  onChange={() => {
                    setDraft("mineruBackend", "cloud")
                    setTestState("idle")
                  }}
                  className="h-4 w-4"
                />
                <span className="text-sm">
                  {t("settings.sections.mineru.cloudBackend", {
                    defaultValue: "Cloud (mineru.net) - requires token, higher quality",
                  })}
                </span>
              </label>
              <label className="flex items-center gap-2">
                <input
                  type="radio"
                  checked={draft.mineruBackend === "local"}
                  onChange={() => {
                    setDraft("mineruBackend", "local")
                    setTestState("idle")
                  }}
                  className="h-4 w-4"
                />
                <span className="text-sm">
                  {t("settings.sections.mineru.localBackend", {
                    defaultValue: "Official self-hosted mineru-api - private, offline",
                  })}
                </span>
              </label>
            </div>
          </div>

          {draft.mineruBackend === "cloud" && (
            <div className="space-y-2">
              <Label htmlFor="mineru-token">
                {t("settings.sections.mineru.token", { defaultValue: "API Token" })}
              </Label>
              <Input
                id="mineru-token"
                type="password"
                value={draft.mineruToken}
                onChange={(e) => {
                  setDraft("mineruToken", e.target.value)
                  setTestState("idle")
                }}
                placeholder={t("settings.sections.mineru.tokenHint", {
                  defaultValue: "Get your token from mineru.net",
                })}
              />
            </div>
          )}

          {draft.mineruBackend === "local" && (
            <div className="space-y-4">
              <div className="space-y-2">
                <Label htmlFor="mineru-local-endpoint">
                  {t("settings.sections.mineru.localEndpoint", {
                    defaultValue: "Local service endpoint",
                  })}
                </Label>
                <Input
                  id="mineru-local-endpoint"
                  type="url"
                  value={draft.mineruLocalEndpoint}
                  onChange={(e) => {
                    setDraft("mineruLocalEndpoint", e.target.value)
                    setTestState("idle")
                  }}
                  placeholder="http://127.0.0.1:8000"
                />
                <p className="text-xs text-muted-foreground">
                  {t("settings.sections.mineru.localInfo", {
                    defaultValue:
                      "Base URL of an official mineru-api or mineru-router service.",
                  })}
                </p>
              </div>
              <div className="space-y-2">
                <Label htmlFor="mineru-local-token">
                  {t("settings.sections.mineru.localToken", {
                    defaultValue: "Local API key (optional)",
                  })}
                </Label>
                <Input
                  id="mineru-local-token"
                  type="password"
                  value={draft.mineruLocalToken}
                  onChange={(e) => {
                    setDraft("mineruLocalToken", e.target.value)
                    setTestState("idle")
                  }}
                  placeholder={t("settings.sections.mineru.localTokenHint", {
                    defaultValue: "Sent as an Authorization: Bearer header",
                  })}
                />
              </div>
            </div>
          )}

          {draft.mineruBackend === "cloud" && (
            <div className="space-y-2">
              <Label htmlFor="mineru-model">
                {t("settings.sections.mineru.model", { defaultValue: "Model Version" })}
              </Label>
              <select
                id="mineru-model"
                className="w-full rounded-md border bg-background px-3 py-2 text-sm focus:outline-none focus:ring-2 focus:ring-ring"
                value={draft.mineruModelVersion}
                onChange={(e) =>
                  setDraft("mineruModelVersion", e.target.value as MineruModelVersion)
                }
              >
                <option value="vlm">
                  {t("settings.sections.mineru.modelVlm", {
                    defaultValue: "VLM (Recommended, best for complex layouts)",
                  })}
                </option>
                <option value="pipeline">
                  {t("settings.sections.mineru.modelPipeline", {
                    defaultValue: "Pipeline (Faster)",
                  })}
                </option>
              </select>
              <p className="text-xs text-muted-foreground">
                {t("settings.sections.mineru.modelHint", {
                  defaultValue:
                    "PDF parsing supports pipeline and vlm. MinerU-HTML is for HTML files and is not used here.",
                })}
              </p>
            </div>
          )}

          {draft.mineruBackend === "local" && (
            <div className="space-y-4">
              <div className="space-y-2">
                <Label htmlFor="mineru-local-backend">{t("settings.sections.mineru.parsingBackend")}</Label>
                <select
                  id="mineru-local-backend"
                  className="w-full rounded-md border bg-background px-3 py-2 text-sm"
                  value={draft.mineruLocalBackend}
                  onChange={(e) =>
                    setDraft("mineruLocalBackend", e.target.value as MineruLocalBackend)
                  }
                >
                  <option value="hybrid-engine">{t("settings.sections.mineru.backendHybrid")}</option>
                  <option value="pipeline">{t("settings.sections.mineru.backendPipeline")}</option>
                  <option value="vlm-engine">{t("settings.sections.mineru.backendVlm")}</option>
                  <option value="hybrid-http-client">{t("settings.sections.mineru.backendHybridHttp")}</option>
                  <option value="vlm-http-client">{t("settings.sections.mineru.backendVlmHttp")}</option>
                </select>
              </div>

              {draft.mineruLocalBackend.startsWith("hybrid-") && (
                <div className="space-y-2">
                  <Label htmlFor="mineru-effort">{t("settings.sections.mineru.effort")}</Label>
                  <select
                    id="mineru-effort"
                    className="w-full rounded-md border bg-background px-3 py-2 text-sm"
                    value={draft.mineruLocalEffort}
                    onChange={(e) =>
                      setDraft("mineruLocalEffort", e.target.value as "medium" | "high")
                    }
                  >
                    <option value="medium">{t("settings.sections.mineru.effortMedium")}</option>
                    <option value="high">{t("settings.sections.mineru.effortHigh")}</option>
                  </select>
                </div>
              )}

              {(draft.mineruLocalBackend === "pipeline" ||
                draft.mineruLocalBackend.startsWith("hybrid-")) && (
                <div className="grid gap-4 sm:grid-cols-2">
                  <div className="space-y-2">
                    <Label htmlFor="mineru-language">
                      {t("settings.sections.mineru.ocrLanguage")}
                    </Label>
                    <Input
                      id="mineru-language"
                      value={draft.mineruLocalLanguage}
                      onChange={(e) => setDraft("mineruLocalLanguage", e.target.value)}
                      placeholder="ch"
                    />
                  </div>
                  <div className="space-y-2">
                    <Label htmlFor="mineru-parse-method">
                      {t("settings.sections.mineru.parseMethod")}
                    </Label>
                    <select
                      id="mineru-parse-method"
                      className="w-full rounded-md border bg-background px-3 py-2 text-sm"
                      value={draft.mineruLocalParseMethod}
                      onChange={(e) =>
                        setDraft(
                          "mineruLocalParseMethod",
                          e.target.value as MineruParseMethod,
                        )
                      }
                    >
                      <option value="auto">{t("settings.sections.mineru.parseAuto")}</option>
                      <option value="txt">{t("settings.sections.mineru.parseText")}</option>
                      <option value="ocr">{t("settings.sections.mineru.parseOcr")}</option>
                    </select>
                  </div>
                </div>
              )}

              {draft.mineruLocalBackend.endsWith("http-client") && (
                <div className="space-y-2">
                  <Label htmlFor="mineru-server-url">{t("settings.sections.mineru.serverUrl")}</Label>
                  <Input
                    id="mineru-server-url"
                    type="url"
                    value={draft.mineruLocalServerUrl}
                    onChange={(e) => setDraft("mineruLocalServerUrl", e.target.value)}
                    placeholder="http://127.0.0.1:30000"
                  />
                </div>
              )}

              <div className="flex flex-wrap gap-4 text-sm">
                <label className="flex items-center gap-2">
                  <input
                    type="checkbox"
                    checked={draft.mineruLocalFormulaEnabled}
                    onChange={(e) => setDraft("mineruLocalFormulaEnabled", e.target.checked)}
                  />
                  {t("settings.sections.mineru.formulaParsing")}
                </label>
                <label className="flex items-center gap-2">
                  <input
                    type="checkbox"
                    checked={draft.mineruLocalTableEnabled}
                    onChange={(e) => setDraft("mineruLocalTableEnabled", e.target.checked)}
                  />
                  {t("settings.sections.mineru.tableParsing")}
                </label>
                <label className="flex items-center gap-2">
                  <input
                    type="checkbox"
                    checked={draft.mineruLocalImageAnalysis}
                    onChange={(e) => setDraft("mineruLocalImageAnalysis", e.target.checked)}
                  />
                  {t("settings.sections.mineru.imageAnalysis")}
                </label>
              </div>
            </div>
          )}

          {draft.mineruBackend === "cloud" && (
            <p className="rounded-md bg-muted/50 px-3 py-2 text-xs text-muted-foreground">
              {t("settings.sections.mineru.testQuotaNotice", {
                defaultValue:
                  "Connection test submits a small demo file to MinerU and may consume a small amount of quota.",
              })}
            </p>
          )}

          <div className="flex items-center gap-3">
            <Button
              variant="outline"
              size="sm"
              onClick={handleTest}
              disabled={
                (draft.mineruBackend === "cloud" && !draft.mineruToken.trim()) ||
                (draft.mineruBackend === "local" && !draft.mineruLocalEndpoint.trim()) ||
                testState === "running"
              }
            >
              {testState === "running"
                ? t("settings.sections.mineru.testing", { defaultValue: "Testing..." })
                : t("settings.sections.mineru.test", { defaultValue: "Test Connection" })}
            </Button>
            {testState === "success" && (
              <span className="text-sm text-green-600">
                {t("settings.sections.mineru.testSuccess", {
                  defaultValue: "Connection successful",
                })}
              </span>
            )}
            {testState === "failed" && (
              <span className="text-sm text-red-600">
                {t("settings.sections.mineru.testFailed", { defaultValue: "Test failed" })}: {testError}
              </span>
            )}
          </div>
        </div>
      )}

      {(engine === "docling" || engine === "marker") && (
        <div className="space-y-4 pl-1">
          <ModelStatusPanel
            status={currentStatus}
            isDownloading={isDownloading}
            downloadTask={downloadTask}
            onDownload={handleDownload}
            onCancel={handleCancelDownload}
          />
          <div className="space-y-2">
            <Label htmlFor={`${engine}-endpoint`}>
              {t("settings.sections.pdfEngine.endpoint", {
                defaultValue: "远程服务地址（可选）",
              })}
            </Label>
            <Input
              id={`${engine}-endpoint`}
              type="url"
              value={engine === "docling" ? draft.pdfDoclingEndpoint : draft.pdfMarkerEndpoint}
              onChange={(e) =>
                setDraft(
                  engine === "docling" ? "pdfDoclingEndpoint" : "pdfMarkerEndpoint",
                  e.target.value,
                )
              }
              placeholder={
                engine === "docling"
                  ? "http://127.0.0.1:5001"
                  : "http://127.0.0.1:8000"
              }
            />
            <p className="text-xs text-muted-foreground">
              {t("settings.sections.pdfEngine.endpointHint", {
                defaultValue:
                  "留空则在本进程内运行。填写地址后改由远程服务解析（例如 docling-serve / marker-api），可把模型推理交给带 GPU 的机器。",
              })}
            </p>
          </div>
        </div>
      )}

      {engine === "paddleocr" && (
        <div className="space-y-4 pl-1">
          <ModelStatusPanel
            status={currentStatus}
            isDownloading={isDownloading}
            downloadTask={downloadTask}
            onDownload={handleDownload}
            onCancel={handleCancelDownload}
          />
          <div className="space-y-2">
            <Label htmlFor="paddleocr-language">
              {t("settings.sections.pdfEngine.language", { defaultValue: "OCR 语言" })}
            </Label>
            <Input
              id="paddleocr-language"
              value={draft.pdfPaddleocrLanguage}
              onChange={(e) => setDraft("pdfPaddleocrLanguage", e.target.value)}
              placeholder="ch"
            />
            <p className="text-xs text-muted-foreground">
              {t("settings.sections.pdfEngine.languageHint", {
                defaultValue: "可选值：ch（中文）、en（英文）、japan、korean 等。",
              })}
            </p>
          </div>
        </div>
      )}

      {engine === "pymupdf" && (
        <div className="space-y-2 pl-1">
          <p className="rounded-md bg-muted/50 px-3 py-2 text-xs text-muted-foreground">
            {t("settings.sections.pdfEngine.pymupdfNote", {
              defaultValue:
                "PyMuPDF 随 uv sync 一并安装，无需下载模型，速度快、体积小，适合以文字为主的 PDF。",
            })}
          </p>
          {currentStatus && !currentStatus.available && (
            <p className="rounded-md border border-red-500/30 bg-red-500/10 px-3 py-2 text-xs text-red-600 dark:text-red-400">
              {t("settings.sections.pdfEngine.notInstalledHint", {
                defaultValue: "依赖未安装，请运行 uv sync。",
              })}
            </p>
          )}
        </div>
      )}

      {engine === "pdfmux" && (
        <div className="space-y-4 pl-1">
          <ModelStatusPanel
            status={currentStatus}
            isDownloading={isDownloading}
            downloadTask={downloadTask}
            onDownload={handleDownload}
            onCancel={handleCancelDownload}
          />
          <div className="space-y-2">
            <Label htmlFor="pdfmux-quality">
              {t("settings.sections.pdfEngine.quality", { defaultValue: "提取质量" })}
            </Label>
            <select
              id="pdfmux-quality"
              className="w-full rounded-md border bg-background px-3 py-2 text-sm"
              value={draft.pdfPdfmuxQuality}
              onChange={(e) => setDraft("pdfPdfmuxQuality", e.target.value as PdfmuxQuality)}
            >
              <option value="fast">{t("settings.sections.pdfEngine.qualityFast")}</option>
              <option value="standard">{t("settings.sections.pdfEngine.qualityStandard")}</option>
              <option value="high">{t("settings.sections.pdfEngine.qualityHigh")}</option>
            </select>
            <p className="text-xs text-muted-foreground">
              {t("settings.sections.pdfEngine.qualityHint", {
                defaultValue:
                  "standard 会先快速提取再逐页审计质量，必要时用 OCR 重提取；high 最准但最慢。",
              })}
            </p>
          </div>
          <p className="rounded-md bg-muted/50 px-3 py-2 text-xs text-muted-foreground">
            {t("settings.sections.pdfEngine.pdfmuxExtras", {
              defaultValue:
                "pdfmux 基础版无需模型；安装 pdfmux[tables] 后可识别表格，并需要下载 Docling 模型。",
            })}
          </p>
        </div>
      )}

      {/* ── Global model download source ─────────────────────────────── */}
      {MODEL_ENGINES.has(engine) && (
        <div className="space-y-2 border-t pt-4">
          <Label>
            {t("settings.sections.pdfEngine.downloadSource", { defaultValue: "模型下载源" })}
          </Label>
          <div className="space-y-1 pl-1">
            <label className="flex items-center gap-2">
              <input
                type="radio"
                checked={draft.pdfModelSource === "cn-mirror"}
                onChange={() => setDraft("pdfModelSource", "cn-mirror")}
                className="h-4 w-4"
              />
              <span className="text-sm">
                {t("settings.sections.pdfEngine.downloadSourceCnMirror", {
                  defaultValue: "国内镜像（hf-mirror.com / 百度 BOS）——推荐",
                })}
              </span>
            </label>
            <label className="flex items-center gap-2">
              <input
                type="radio"
                checked={draft.pdfModelSource === "official"}
                onChange={() => setDraft("pdfModelSource", "official")}
                className="h-4 w-4"
              />
              <span className="text-sm">
                {t("settings.sections.pdfEngine.downloadSourceOfficial", {
                  defaultValue: "官方源（HuggingFace）",
                })}
              </span>
            </label>
          </div>
          <p className="text-xs text-muted-foreground">
            {t("settings.sections.pdfEngine.downloadSourceHint", {
              defaultValue:
                "该选项对所有需要模型的引擎生效。模型会下载到引擎官方的缓存目录，离线部署时拷贝整个目录即可。",
            })}
          </p>
        </div>
      )}

      <p className="rounded-md border border-blue-500/30 bg-blue-500/10 px-3 py-2 text-xs text-blue-800 dark:text-blue-200">
        {t("settings.sections.pdfEngine.engineSwitched", {
          defaultValue:
            "引擎已切换——对之后导入的 PDF 生效；已摄取的 PDF 需重新扫描原始资料后才会用新引擎重新解析。",
        })}
      </p>
    </div>
  )
}

/** The model badge + download button shown for the model-backed engines. */
function ModelStatusPanel({
  status,
  isDownloading,
  downloadTask,
  onDownload,
  onCancel,
}: {
  status: PdfEngineStatus | null
  isDownloading: boolean
  downloadTask: PdfEngineStatus["download"]
  onDownload: () => void
  onCancel: () => void
}) {
  const { t } = useTranslation()
  const percent = downloadTask?.percent ?? 0

  return (
    <div className="space-y-2 rounded-md border p-3">
      <div className="flex flex-wrap items-center gap-3">
        <span className="text-sm">
          {t("settings.sections.pdfEngine.modelStatus", { defaultValue: "模型状态" })}:{" "}
          {isDownloading ? (
            <span className="text-amber-600 dark:text-amber-400">
              {t("settings.sections.pdfEngine.modelDownloading", { defaultValue: "下载中" })}
            </span>
          ) : status?.modelsReady ? (
            <span className="text-green-600 dark:text-green-400">
              {t("settings.sections.pdfEngine.modelReady", { defaultValue: "模型已就绪" })}
            </span>
          ) : (
            <span className="text-muted-foreground">
              {t("settings.sections.pdfEngine.modelMissing", { defaultValue: "未下载模型" })}
            </span>
          )}
        </span>
        {isDownloading ? (
          <Button variant="outline" size="sm" onClick={onCancel}>
            {t("settings.sections.pdfEngine.modelCancel", { defaultValue: "取消下载" })}
          </Button>
        ) : (
          <Button
            variant="outline"
            size="sm"
            onClick={onDownload}
            disabled={status?.available === false}
          >
            {t("settings.sections.pdfEngine.modelDownload", { defaultValue: "下载模型" })}
          </Button>
        )}
      </div>
      {isDownloading && (
        <div className="space-y-1">
          <div className="h-2 w-full overflow-hidden rounded-full bg-muted">
            <div
              className="h-full rounded-full bg-primary transition-[width]"
              style={{ width: `${Math.max(2, percent)}%` }}
            />
          </div>
          <p className="text-xs text-muted-foreground">
            {percent}% {downloadTask?.message ? `· ${downloadTask.message}` : ""}
          </p>
        </div>
      )}
      {status?.modelUrls && status.modelUrls.length > 0 && (
        <div className="space-y-1 text-xs text-muted-foreground">
          {status.modelUrls.map((item) => (
            <p key={item.url} className="break-all">
              {t(`settings.sections.${item.labelKey}`, { param: item.param })}{" "}
              <a
                className="text-primary underline underline-offset-2"
                href={item.url}
                target="_blank"
                rel="noreferrer"
              >
                {item.url}
              </a>
            </p>
          ))}
        </div>
      )}
      {!isDownloading && downloadTask?.state === "failed" && downloadTask.error && (
        <p className="text-xs text-red-600 dark:text-red-400">{downloadTask.error}</p>
      )}
      {!isDownloading && downloadTask?.state === "cancelled" && (
        <p className="text-xs text-muted-foreground">
          {downloadTask.error
            || t("settings.sections.pdfEngine.modelCancelled", { defaultValue: "下载已取消" })}
        </p>
      )}
    </div>
  )
}
