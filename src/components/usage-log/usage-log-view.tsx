import { useCallback, useEffect, useMemo, useRef, useState, type ReactNode } from "react"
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
  crossesLocalYear,
  customTrendBucketMs,
  formatDurationCell,
  formatLocalTime,
  formatMetricNumber,
  formatTokens,
  formatTrendTick,
  localDayEndMs,
  localDayStartMs,
  parseLocalDateTimeInput,
  trendTickIndices,
  validateTrendRangeInput,
  type TrendRangeErrorReason,
  type UsageLogSummary,
  type UsageLogsResponse,
  type UsageMetrics,
  type UsageTimeseriesResponse,
} from "./usage-format"
import { UsageLogDetail } from "./usage-log-detail"

const PAGE_SIZE = 50
const ALL = "all"
const HOUR_MS = 3_600_000
const DAY_MS = 24 * HOUR_MS
const WINDOW_OPTIONS = [
  { value: 60_000, labelKey: "usageLog.window1m" },
  { value: 300_000, labelKey: "usageLog.window5m" },
  { value: 3_600_000, labelKey: "usageLog.window1h" },
] as const

type TrendRange = "24h" | "3d" | "7d" | "custom"

const TREND_RANGE_OPTIONS = [
  { value: "24h", labelKey: "usageLog.trend24h", rangeMs: 24 * HOUR_MS, bucketMs: 2 * HOUR_MS },
  { value: "3d", labelKey: "usageLog.trend3d", rangeMs: 72 * HOUR_MS, bucketMs: DAY_MS },
  { value: "7d", labelKey: "usageLog.trend7d", rangeMs: 168 * HOUR_MS, bucketMs: DAY_MS },
] as const

// A custom range with hour-scale buckets is thinned to this many "MM-DD HH:mm"
// labels: the 666-unit plot fits at most ~11 of them (~58 units each) without
// overlap. Day-scale "MM-DD" labels are narrow enough that 16 still fit.
const TREND_MAX_DATETIME_TICKS = 11

const TREND_RANGE_ERROR_KEYS: Record<TrendRangeErrorReason, string> = {
  required: "usageLog.trendRangeRequired",
  invalidDate: "usageLog.trendDateInvalid",
  order: "usageLog.trendRangeInvalid",
  tooLong: "usageLog.trendRangeTooLong",
  tooManyBuckets: "usageLog.trendRangeTooManyBuckets",
}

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
  const [windowMs, setWindowMs] = useState<number>(60_000)
  const [trendTick, setTrendTick] = useState(0)
  const [trendRange, setTrendRange] = useState<TrendRange>("24h")
  const [trendStartDraft, setTrendStartDraft] = useState("")
  const [trendEndDraft, setTrendEndDraft] = useState("")
  const [trendStartApplied, setTrendStartApplied] = useState("")
  const [trendEndApplied, setTrendEndApplied] = useState("")
  const [trendRangeError, setTrendRangeError] = useState<string | null>(null)
  const [timeseries, setTimeseries] = useState<UsageTimeseriesResponse | null>(null)
  const [trendLoading, setTrendLoading] = useState(false)
  const [trendError, setTrendError] = useState<string | null>(null)
  const trendRequest = useRef(0)

  // Metrics: fetch on mount/window change, then poll every 10 seconds.
  useEffect(() => {
    let cancelled = false
    const loadMetrics = async () => {
      try {
        const res = await requestJson<UsageMetrics & { ok: boolean }>(
          apiPath("/usage/metrics", { windowMs }),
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
  }, [reloadTick, windowMs])

  // The trend chart owns its time range (independent from the list's day
  // filters): preset ranges slide with the current time, while a custom range
  // only changes when the user applies new bounds. Every request anchors
  // buckets at the range start via bucketOriginMs so preset ranges keep a
  // fixed bucket count regardless of the wall clock.
  useEffect(() => {
    const requestId = ++trendRequest.current
    let rangeStart: number
    let rangeEnd: number
    let bucketMs: number
    if (trendRange === "custom") {
      const appliedStart = parseLocalDateTimeInput(trendStartApplied)
      const appliedEnd = parseLocalDateTimeInput(trendEndApplied)
      if (appliedStart === null || appliedEnd === null || appliedStart >= appliedEnd) {
        setTimeseries(null)
        setTrendError(null)
        setTrendLoading(false)
        return
      }
      rangeStart = appliedStart
      rangeEnd = appliedEnd
      bucketMs = customTrendBucketMs(rangeEnd - rangeStart)
    } else {
      const preset =
        TREND_RANGE_OPTIONS.find((option) => option.value === trendRange) ??
        TREND_RANGE_OPTIONS[0]
      rangeEnd = Date.now()
      rangeStart = rangeEnd - preset.rangeMs
      bucketMs = preset.bucketMs
    }
    setTrendLoading(true)
    setTrendError(null)
    let cancelled = false
    requestJson<UsageTimeseriesResponse>(
      apiPath("/usage/timeseries", {
        bucketMs,
        startMs: rangeStart,
        endMs: rangeEnd,
        bucketOriginMs: rangeStart,
        source: source === ALL ? undefined : source,
        provider: provider === ALL ? undefined : provider,
        model: model === ALL ? undefined : model,
        status: status === ALL ? undefined : status,
      }),
    )
      .then((res) => {
        if (!cancelled && requestId === trendRequest.current) setTimeseries(res)
      })
      .catch((err: unknown) => {
        if (!cancelled && requestId === trendRequest.current) {
          setTrendError(err instanceof Error ? err.message : String(err))
        }
      })
      .finally(() => {
        if (!cancelled && requestId === trendRequest.current) setTrendLoading(false)
      })
    return () => { cancelled = true }
  }, [
    trendRange,
    trendStartApplied,
    trendEndApplied,
    source,
    provider,
    model,
    status,
    reloadTick,
    trendTick,
  ])

  // Preset ranges slide with the metrics poll so a view left open does not
  // show stale data. A custom range stays fixed, so it must not refetch every
  // 10 seconds (manual refresh still refetches the applied window).
  useEffect(() => {
    if (trendRange === "custom") return
    const timer = window.setInterval(() => setTrendTick((value) => value + 1), 10_000)
    return () => window.clearInterval(timer)
  }, [trendRange])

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
  const windowSelectOptions = useMemo<SelectOption[]>(
    () => WINDOW_OPTIONS.map((option) => ({
      value: String(option.value),
      label: t(option.labelKey),
    })),
    [t],
  )
  const windowLabel = t(
    WINDOW_OPTIONS.find((option) => option.value === windowMs)?.labelKey ?? "usageLog.window1m",
  )

  const totalPages = Math.max(1, Math.ceil(total / PAGE_SIZE))
  const currentPage = Math.floor(offset / PAGE_SIZE) + 1

  const resetAndSet = (setter: (value: string) => void) => (value: string) => {
    setOffset(0)
    setter(value)
  }

  const handleTrendRangeChange = (range: TrendRange) => {
    setTrendRange(range)
    setTrendRangeError(null)
  }

  const handleTrendStartDraftChange = (value: string) => {
    setTrendStartDraft(value)
    setTrendRangeError(null)
  }

  const handleTrendEndDraftChange = (value: string) => {
    setTrendEndDraft(value)
    setTrendRangeError(null)
  }

  const handleTrendApply = () => {
    const result = validateTrendRangeInput(trendStartDraft, trendEndDraft)
    if (!result.ok) {
      setTrendRangeError(t(TREND_RANGE_ERROR_KEYS[result.reason]))
      return
    }
    setTrendRangeError(null)
    setTrendStartApplied(trendStartDraft.trim())
    setTrendEndApplied(trendEndDraft.trim())
    setTrendRange("custom")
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
        <div className="flex flex-wrap items-end justify-between gap-3">
          <div className="text-xs text-muted-foreground">
            {t("usageLog.completionScope", { window: windowLabel })}
          </div>
          <FilterField label={t("usageLog.window")}>
            <FilterSelect
              value={String(windowMs)}
              options={windowSelectOptions}
              onChange={(value) => setWindowMs(Number(value) || 60_000)}
            />
          </FilterField>
        </div>

        <div className="grid grid-cols-2 gap-3 lg:grid-cols-5">
          <MetricCard
            label={t("usageLog.rpm")}
            value={metrics ? formatMetricNumber(metrics.rpm) : "-"}
          />
          <MetricCard
            label={t("usageLog.tpm")}
            value={metrics ? formatMetricNumber(metrics.tpm) : "-"}
          />
          <MetricCard
            label={t("usageLog.inFlight")}
            value={metrics ? metrics.inFlight.toLocaleString("en-US") : "-"}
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

        <UsageTrendChart
          data={timeseries}
          loading={trendLoading}
          error={trendError}
          trendRange={trendRange}
          startDraft={trendStartDraft}
          endDraft={trendEndDraft}
          rangeError={trendRangeError}
          onRangeChange={handleTrendRangeChange}
          onStartDraftChange={handleTrendStartDraftChange}
          onEndDraftChange={handleTrendEndDraftChange}
          onApply={handleTrendApply}
        />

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
                    <td className="max-w-[200px] px-3 py-2">
                      <div className="flex min-w-0 items-center gap-1">
                        <span className="truncate" title={log.model}>{log.model}</span>
                        <span
                          className={`shrink-0 rounded px-1.5 py-0.5 text-[10px] font-medium ${
                            log.stream === 1
                              ? "bg-sky-500/15 text-sky-600"
                              : "bg-muted text-muted-foreground"
                          }`}
                        >
                          {log.stream === 1
                            ? t("usageLog.streamBadge")
                            : t("usageLog.nonStreamBadge")}
                        </span>
                      </div>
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

function UsageTrendChart({
  data,
  loading,
  error,
  trendRange,
  startDraft,
  endDraft,
  rangeError,
  onRangeChange,
  onStartDraftChange,
  onEndDraftChange,
  onApply,
}: {
  data: UsageTimeseriesResponse | null
  loading: boolean
  error: string | null
  trendRange: TrendRange
  startDraft: string
  endDraft: string
  rangeError: string | null
  onRangeChange: (range: TrendRange) => void
  onStartDraftChange: (value: string) => void
  onEndDraftChange: (value: string) => void
  onApply: () => void
}) {
  const { t } = useTranslation()
  const buckets = data?.buckets ?? []
  const maxTokens = Math.max(1, ...buckets.map((bucket) => bucket.tokens))
  const maxRequests = Math.max(1, ...buckets.map((bucket) => bucket.requests))
  const width = 720
  const height = 150
  const padding = { left: 42, right: 12, top: 12, bottom: 24 }
  const plotWidth = width - padding.left - padding.right
  const plotHeight = height - padding.top - padding.bottom
  const slotWidth = buckets.length > 0 ? plotWidth / buckets.length : plotWidth
  const barWidth = Math.max(2, slotWidth * 0.66)
  const baseline = padding.top + plotHeight
  const points = buckets.map((bucket, index) => {
    const x = padding.left + slotWidth * (index + 0.5)
    const y = baseline - (bucket.requests / maxRequests) * plotHeight
    return `${x.toFixed(1)},${y.toFixed(1)}`
  }).join(" ")
  // Hour-scale buckets show date + time; day-scale buckets show the date.
  const tickMode = data && data.bucketMs < DAY_MS ? "datetime" : "date"
  // Custom ranges crossing a year include the year in ticks and the summary.
  const includeYear =
    trendRange === "custom" && data !== null && crossesLocalYear(data.startMs, data.endMs)
  const rangeLabel = data
    ? `${formatTrendTick(data.startMs, tickMode, includeYear)} – ${formatTrendTick(data.endMs, tickMode, includeYear)}`
    : ""
  // Preset ranges label every bucket (A2/A3). Custom ranges thin labels so
  // wide "MM-DD HH:mm" text never overlaps; day-scale labels keep 16.
  const maxTickLabels =
    trendRange === "custom" && tickMode === "datetime" ? TREND_MAX_DATETIME_TICKS : buckets.length
  const tickIndices = trendTickIndices(buckets.length, maxTickLabels)
  const rangeInputClass =
    "h-8 rounded-md border border-input bg-background px-2 text-xs outline-none focus-visible:ring-2 focus-visible:ring-ring"

  return (
    <div className="rounded-lg border bg-background px-4 py-3">
      <div className="flex flex-wrap items-start justify-between gap-3">
        <div className="flex flex-wrap items-center gap-2">
          <div className="text-xs font-medium">{t("usageLog.trendTitle")}</div>
          <div className="flex items-center gap-1" role="group">
            {TREND_RANGE_OPTIONS.map((option) => {
              const active = trendRange === option.value
              return (
                <Button
                  key={option.value}
                  size="sm"
                  variant={active ? "default" : "outline"}
                  aria-pressed={active}
                  onClick={() => onRangeChange(option.value)}
                >
                  {t(option.labelKey)}
                </Button>
              )
            })}
          </div>
        </div>
        <div className="flex flex-col items-end gap-1">
          <div className="flex flex-wrap items-end gap-2">
            <label className="flex flex-col gap-1 text-[11px] text-muted-foreground">
              {t("usageLog.trendStart")}
              <input
                type="datetime-local"
                step={60}
                value={startDraft}
                onChange={(event) => onStartDraftChange(event.target.value)}
                className={rangeInputClass}
              />
            </label>
            <label className="flex flex-col gap-1 text-[11px] text-muted-foreground">
              {t("usageLog.trendEnd")}
              <input
                type="datetime-local"
                step={60}
                value={endDraft}
                onChange={(event) => onEndDraftChange(event.target.value)}
                className={rangeInputClass}
              />
            </label>
            <Button variant="outline" size="sm" className="h-8" onClick={onApply}>
              {t("usageLog.trendApply")}
            </Button>
          </div>
          {rangeError && (
            <div role="alert" className="text-[11px] text-red-600">
              {rangeError}
            </div>
          )}
        </div>
      </div>
      {error ? (
        <div className="py-6 text-center text-xs text-red-600">
          {t("usageLog.trendLoadFailed")}: {error}
        </div>
      ) : loading && buckets.length === 0 ? (
        <div className="py-6 text-center text-xs text-muted-foreground">
          {t("usageLog.loading")}
        </div>
      ) : buckets.length === 0 ? (
        <div className="py-6 text-center text-xs text-muted-foreground">
          {t("usageLog.trendEmpty")}
        </div>
      ) : (
        <svg
          viewBox={`0 0 ${width} ${height}`}
          className="mt-2 h-36 w-full"
          role="img"
          aria-label={t("usageLog.trendTitle")}
          preserveAspectRatio="none"
        >
          <line
            x1={padding.left}
            y1={baseline}
            x2={width - padding.right}
            y2={baseline}
            className="stroke-border"
            strokeWidth="1"
          />
          <line
            x1={padding.left}
            y1={padding.top}
            x2={padding.left}
            y2={baseline}
            className="stroke-border"
            strokeWidth="1"
          />
          <g className="fill-primary/40">
            {buckets.map((bucket, index) => {
              const barHeight = (bucket.tokens / maxTokens) * plotHeight
              const x = padding.left + slotWidth * index + (slotWidth - barWidth) / 2
              return (
                <rect
                  key={bucket.bucketStart}
                  x={x}
                  y={baseline - barHeight}
                  width={barWidth}
                  height={barHeight}
                  rx="1"
                >
                  <title>
                    {`${formatTrendTick(bucket.bucketStart, tickMode, includeYear)} · ${bucket.tokens} ${t("usageLog.tokensLegend")} · ${bucket.requests} ${t("usageLog.requestsLegend")}`}
                  </title>
                </rect>
              )
            })}
          </g>
          <polyline
            fill="none"
            points={points}
            className="stroke-amber-500"
            strokeWidth="1.5"
            vectorEffect="non-scaling-stroke"
          />
          <text
            x={padding.left - 4}
            y={padding.top + 4}
            textAnchor="end"
            className="fill-muted-foreground text-[9px]"
          >
            {maxTokens}
          </text>
          <text
            x={padding.left - 4}
            y={baseline}
            textAnchor="end"
            className="fill-muted-foreground text-[9px]"
          >
            0
          </text>
          {tickIndices.map((index) => {
            const bucket = buckets[index]
            return (
              <text
                key={bucket.bucketStart}
                x={padding.left + slotWidth * (index + 0.5)}
                y={height - 6}
                textAnchor="middle"
                className="fill-muted-foreground text-[9px]"
              >
                {formatTrendTick(bucket.bucketStart, tickMode, includeYear)}
              </text>
            )
          })}
        </svg>
      )}
      <div className="mt-2 flex flex-wrap items-center gap-3 text-[10px] text-muted-foreground">
        <span>{rangeLabel}</span>
        <span className="inline-flex items-center gap-1">
          <span className="inline-block h-2 w-3 rounded-sm bg-primary/40" />
          {t("usageLog.tokensLegend")}
        </span>
        <span className="inline-flex items-center gap-1">
          <span className="inline-block h-0.5 w-3 bg-amber-500" />
          {t("usageLog.requestsLegend")}
        </span>
      </div>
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
