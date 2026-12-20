import { useCallback, useEffect, useMemo, useState, type ReactNode } from "react"
import { useTranslation } from "react-i18next"
import { ChevronLeft, ChevronRight, RefreshCw } from "lucide-react"
import { Button } from "@/components/ui/button"
import {
  Select,
  SelectItem,
  SelectItemText,
  SelectPopup,
  SelectPortal,
  SelectPositioner,
  SelectTrigger,
  SelectValue,
} from "@/components/ui/select"
import { requestJson } from "@/lib/transport/http"
import { apiPath } from "@/lib/transport/runtime"
import {
  formatDurationCell,
  formatLocalTime,
  formatTokens,
  localDayEndMs,
  localDayStartMs,
  type UsageLogSummary,
  type UsageLogsResponse,
  type UsageMetrics,
} from "./usage-format"
import { UsageLogDetail } from "./usage-log-detail"

const PAGE_SIZE = 50
const ALL = "all"

interface SelectOption {
  value: string
  label: string
}

function mergeOptions(previous: string[], incoming: string[]): string[] {
  const merged = new Set(previous)
  for (const value of incoming) {
    if (value) merged.add(value)
  }
  return Array.from(merged).sort()
}

function statusBadgeClass(status: string): string {
  if (status === "ok") return "bg-emerald-500/15 text-emerald-600"
  if (status === "error") return "bg-red-500/15 text-red-600"
  if (status === "cancelled") return "bg-amber-500/15 text-amber-600"
  return "bg-muted text-muted-foreground"
}

function sourceBadgeClass(source: string): string {
  if (source === "agent") return "bg-blue-500/15 text-blue-600"
  if (source === "proxy") return "bg-purple-500/15 text-purple-600"
  if (source === "embedding") return "bg-teal-500/15 text-teal-600"
  return "bg-muted text-muted-foreground"
}

export function UsageLogView() {
  const { t } = useTranslation()
  const [metrics, setMetrics] = useState<UsageMetrics | null>(null)
  const [logs, setLogs] = useState<UsageLogSummary[]>([])
  const [total, setTotal] = useState(0)
  const [offset, setOffset] = useState(0)
  const [loading, setLoading] = useState(false)
  const [error, setError] = useState<string | null>(null)
  const [startDate, setStartDate] = useState("")
  const [endDate, setEndDate] = useState("")
  const [source, setSource] = useState(ALL)
  const [provider, setProvider] = useState(ALL)
  const [model, setModel] = useState(ALL)
  const [status, setStatus] = useState(ALL)
  const [providers, setProviders] = useState<string[]>([])
  const [models, setModels] = useState<string[]>([])
  const [selectedId, setSelectedId] = useState<number | null>(null)
  const [reloadTick, setReloadTick] = useState(0)

  // Metrics: fetch on mount, then poll every 10 seconds.
  useEffect(() => {
    let cancelled = false
    const loadMetrics = async () => {
      try {
        const res = await requestJson<UsageMetrics & { ok: boolean }>(
          apiPath("/usage/metrics"),
        )
        if (!cancelled) setMetrics(res)
      } catch {
        // Poll errors are non-fatal; keep the last known values.
      }
    }
    void loadMetrics()
    const timer = window.setInterval(() => {
      void loadMetrics()
    }, 10_000)
    return () => {
      cancelled = true
      window.clearInterval(timer)
    }
  }, [reloadTick])

  const loadLogs = useCallback(async () => {
    setLoading(true)
    setError(null)
    try {
      const startMs = localDayStartMs(startDate)
      const endMs = localDayEndMs(endDate)
      const res = await requestJson<UsageLogsResponse>(
        apiPath("/usage/logs", {
          startMs: startMs ?? undefined,
          endMs: endMs ?? undefined,
          source: source === ALL ? undefined : source,
          provider: provider === ALL ? undefined : provider,
          model: model === ALL ? undefined : model,
          status: status === ALL ? undefined : status,
          limit: PAGE_SIZE,
          offset,
        }),
      )
      const rows = res.logs ?? []
      setLogs(rows)
      setTotal(res.total ?? 0)
      setProviders((prev) => mergeOptions(prev, rows.map((row) => row.provider)))
      setModels((prev) => mergeOptions(prev, rows.map((row) => row.model)))
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err))
    } finally {
      setLoading(false)
    }
  }, [startDate, endDate, source, provider, model, status, offset, reloadTick])

  useEffect(() => {
    void loadLogs()
  }, [loadLogs])

  const sourceOptions = useMemo<SelectOption[]>(
    () => [
      { value: ALL, label: t("usageLog.allSources") },
      ...["agent", "proxy", "embedding"].map((value) => ({
        value,
        label: t(`usageLog.sources.${value}`),
      })),
    ],
    [t],
  )
  const statusOptions = useMemo<SelectOption[]>(
    () => [
      { value: ALL, label: t("usageLog.allStatuses") },
      ...["ok", "error", "cancelled"].map((value) => ({
        value,
        label: t(`usageLog.statuses.${value}`),
      })),
    ],
    [t],
  )
  const providerOptions = useMemo<SelectOption[]>(
    () => [
      { value: ALL, label: t("usageLog.allProviders") },
      ...providers.map((value) => ({ value, label: value })),
    ],
    [providers, t],
  )
  const modelOptions = useMemo<SelectOption[]>(
    () => [
      { value: ALL, label: t("usageLog.allModels") },
      ...models.map((value) => ({ value, label: value })),
    ],
    [models, t],
  )

  const totalPages = Math.max(1, Math.ceil(total / PAGE_SIZE))
  const currentPage = Math.floor(offset / PAGE_SIZE) + 1

  const resetAndSet = (setter: (value: string) => void) => (value: string) => {
    setOffset(0)
    setter(value)
  }

  return (
    <div className="flex h-full flex-col overflow-hidden">
      <header className="flex items-center justify-between gap-3 border-b px-6 py-4">
        <div>
          <h1 className="text-lg font-semibold">{t("usageLog.title")}</h1>
          <p className="text-xs text-muted-foreground">{t("usageLog.estimatedHint")}</p>
        </div>
        <Button
          variant="outline"
          size="sm"
          onClick={() => setReloadTick((value) => value + 1)}
          disabled={loading}
        >
          <RefreshCw className={`h-3.5 w-3.5 ${loading ? "animate-spin" : ""}`} />
          {t("usageLog.refresh")}
        </Button>
      </header>

      <div className="flex-1 space-y-4 overflow-y-auto px-6 py-4">
        <div className="grid grid-cols-2 gap-3 lg:grid-cols-4">
          <MetricCard
            label={t("usageLog.rpm")}
            value={metrics ? metrics.rpm.toLocaleString("en-US") : "-"}
          />
          <MetricCard
            label={t("usageLog.tpm")}
            value={metrics ? metrics.tpm.toLocaleString("en-US") : "-"}
          />
          <MetricCard
            label={t("usageLog.totalRequests")}
            value={metrics ? metrics.totalRequests.toLocaleString("en-US") : "-"}
          />
          <MetricCard
            label={t("usageLog.totalTokens")}
            value={metrics ? metrics.totalTokens.toLocaleString("en-US") : "-"}
          />
        </div>

        {metrics && metrics.droppedCount > 0 && (
          <div className="rounded-md border border-amber-500/30 bg-amber-500/10 px-3 py-2 text-xs text-amber-700">
            {t("usageLog.dropped")}: {metrics.droppedCount}
          </div>
        )}

        <div className="flex flex-wrap items-end gap-3">
          <FilterField label={t("usageLog.startDate")}>
            <input
              type="date"
              value={startDate}
              onChange={(event) => {
                setOffset(0)
                setStartDate(event.target.value)
              }}
              className="h-8 rounded-md border border-input bg-background px-2 text-xs outline-none focus-visible:ring-2 focus-visible:ring-ring"
            />
          </FilterField>
          <FilterField label={t("usageLog.endDate")}>
            <input
              type="date"
              value={endDate}
              onChange={(event) => {
                setOffset(0)
                setEndDate(event.target.value)
              }}
              className="h-8 rounded-md border border-input bg-background px-2 text-xs outline-none focus-visible:ring-2 focus-visible:ring-ring"
            />
          </FilterField>
          <FilterField label={t("usageLog.source")}>
            <FilterSelect
              value={source}
              options={sourceOptions}
              onChange={resetAndSet(setSource)}
            />
          </FilterField>
          <FilterField label={t("usageLog.provider")}>
            <FilterSelect
              value={provider}
              options={providerOptions}
              onChange={resetAndSet(setProvider)}
            />
          </FilterField>
          <FilterField label={t("usageLog.model")}>
            <FilterSelect
              value={model}
              options={modelOptions}
              onChange={resetAndSet(setModel)}
            />
          </FilterField>
          <FilterField label={t("usageLog.status")}>
            <FilterSelect
              value={status}
              options={statusOptions}
              onChange={resetAndSet(setStatus)}
            />
          </FilterField>
        </div>

        {error && (
          <div className="rounded-md border border-red-500/30 bg-red-500/10 px-3 py-2 text-xs text-red-600">
            {t("usageLog.loadFailed")}: {error}
          </div>
        )}

        <div className="overflow-x-auto rounded-lg border">
          <table className="w-full border-collapse text-left text-xs">
            <thead className="bg-muted/50 text-muted-foreground">
              <tr>
                <th className="px-3 py-2 font-medium">{t("usageLog.columns.time")}</th>
                <th className="px-3 py-2 font-medium">{t("usageLog.columns.source")}</th>
                <th className="px-3 py-2 font-medium">{t("usageLog.columns.provider")}</th>
                <th className="px-3 py-2 font-medium">{t("usageLog.columns.model")}</th>
                <th className="px-3 py-2 font-medium">{t("usageLog.columns.status")}</th>
                <th className="px-3 py-2 text-right font-medium">{t("usageLog.columns.duration")}</th>
                <th className="px-3 py-2 text-right font-medium">{t("usageLog.columns.firstToken")}</th>
                <th className="px-3 py-2 text-right font-medium">{t("usageLog.columns.inputTokens")}</th>
                <th className="px-3 py-2 text-right font-medium">{t("usageLog.columns.outputTokens")}</th>
              </tr>
            </thead>
            <tbody>
              {logs.length === 0 ? (
                <tr>
                  <td colSpan={9} className="px-3 py-8 text-center text-muted-foreground">
                    {loading ? t("usageLog.loading") : t("usageLog.empty")}
                  </td>
                </tr>
              ) : (
                logs.map((log) => (
                  <tr
                    key={log.id}
                    onClick={() => setSelectedId(log.id)}
                    className="cursor-pointer border-t hover:bg-muted/40"
                  >
                    <td className="whitespace-nowrap px-3 py-2">
                      {formatLocalTime(log.started_at)}
                    </td>
                    <td className="px-3 py-2">
                      <span
                        className={`inline-flex rounded px-1.5 py-0.5 text-[10px] font-medium ${sourceBadgeClass(log.source)}`}
                      >
                        {t(`usageLog.sources.${log.source}`, { defaultValue: log.source })}
                      </span>
                    </td>
                    <td className="max-w-[140px] truncate px-3 py-2" title={log.provider}>
                      {log.provider}
                    </td>
                    <td className="max-w-[180px] truncate px-3 py-2" title={log.model}>
                      {log.model}
                    </td>
                    <td className="px-3 py-2">
                      <span
                        className={`inline-flex rounded px-1.5 py-0.5 text-[10px] font-medium ${statusBadgeClass(log.status)}`}
                      >
                        {t(`usageLog.statuses.${log.status}`, { defaultValue: log.status })}
                      </span>
                    </td>
                    <td className="whitespace-nowrap px-3 py-2 text-right">
                      {formatDurationCell(log.duration_ms)}
                    </td>
                    <td className="whitespace-nowrap px-3 py-2 text-right">
                      {formatDurationCell(log.first_token_ms)}
                    </td>
                    <td className="whitespace-nowrap px-3 py-2 text-right">
                      {formatTokens(log.input_tokens, log.token_source)}
                    </td>
                    <td className="whitespace-nowrap px-3 py-2 text-right">
                      {formatTokens(log.output_tokens, log.token_source)}
                    </td>
                  </tr>
                ))
              )}
            </tbody>
          </table>
        </div>

        <div className="flex items-center justify-end gap-2 text-xs text-muted-foreground">
          <span>{t("usageLog.pageInfo", { page: currentPage, pages: totalPages })}</span>
          <Button
            variant="outline"
            size="sm"
            disabled={loading || offset <= 0}
            onClick={() => setOffset(Math.max(0, offset - PAGE_SIZE))}
          >
            <ChevronLeft className="h-3.5 w-3.5" />
            {t("usageLog.prev")}
          </Button>
          <Button
            variant="outline"
            size="sm"
            disabled={loading || offset + PAGE_SIZE >= total}
            onClick={() => setOffset(offset + PAGE_SIZE)}
          >
            {t("usageLog.next")}
            <ChevronRight className="h-3.5 w-3.5" />
          </Button>
        </div>
      </div>

      {selectedId !== null && (
        <UsageLogDetail logId={selectedId} onClose={() => setSelectedId(null)} />
      )}
    </div>
  )
}

function MetricCard({ label, value }: { label: string; value: string }) {
  return (
    <div className="rounded-lg border bg-background px-4 py-3">
      <div className="text-[11px] text-muted-foreground">{label}</div>
      <div className="mt-1 text-xl font-semibold tabular-nums">{value}</div>
    </div>
  )
}

function FilterField({ label, children }: { label: string; children: ReactNode }) {
  return (
    <div className="flex flex-col gap-1">
      <span className="text-[11px] text-muted-foreground">{label}</span>
      {children}
    </div>
  )
}

function FilterSelect({
  value,
  options,
  onChange,
}: {
  value: string
  options: SelectOption[]
  onChange: (value: string) => void
}) {
  return (
    <Select
      value={value}
      onValueChange={(next) => onChange(String(next))}
      items={options}
    >
      <SelectTrigger className="w-36">
        <SelectValue />
      </SelectTrigger>
      <SelectPortal>
        <SelectPositioner align="start">
          <SelectPopup>
            {options.map((option) => (
              <SelectItem key={option.value} value={option.value}>
                <SelectItemText>{option.label}</SelectItemText>
              </SelectItem>
            ))}
          </SelectPopup>
        </SelectPositioner>
      </SelectPortal>
    </Select>
  )
}
