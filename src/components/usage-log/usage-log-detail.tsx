import { useEffect, useState } from "react"
import { useTranslation } from "react-i18next"
import { Check, Copy } from "lucide-react"
import { Button } from "@/components/ui/button"
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog"
import { requestJson } from "@/lib/transport/http"
import { apiPath } from "@/lib/transport/runtime"
import {
  buildFormattedResponse,
  formatDurationCell,
  formatLocalTime,
  formatTokens,
  prettyJson,
  type UsageLogDetailData,
} from "./usage-format"

type DetailTab = "request" | "responseRaw" | "responseFormatted"

export function UsageLogDetail({
  logId,
  onClose,
}: {
  logId: number
  onClose: () => void
}) {
  const { t } = useTranslation()
  const [detail, setDetail] = useState<UsageLogDetailData | null>(null)
  const [loading, setLoading] = useState(true)
  const [error, setError] = useState<string | null>(null)
  const [tab, setTab] = useState<DetailTab>("request")
  const [copied, setCopied] = useState(false)

  useEffect(() => {
    let cancelled = false
    setLoading(true)
    setError(null)
    setTab("request")
    setCopied(false)
    requestJson<{ log: UsageLogDetailData }>(apiPath(`/usage/logs/${logId}`))
      .then((res) => {
        if (!cancelled) setDetail(res.log)
      })
      .catch((err: unknown) => {
        if (!cancelled) setError(err instanceof Error ? err.message : String(err))
      })
      .finally(() => {
        if (!cancelled) setLoading(false)
      })
    return () => {
      cancelled = true
    }
  }, [logId])

  const content =
    tab === "request"
      ? prettyJson(detail?.request_body)
      : tab === "responseRaw"
        ? (detail?.response_body ?? "")
        : buildFormattedResponse(detail?.response_body)

  const handleCopy = () => {
    if (!content || !navigator.clipboard) return
    void navigator.clipboard
      .writeText(content)
      .then(() => {
        setCopied(true)
        window.setTimeout(() => setCopied(false), 1500)
      })
      .catch(() => {})
  }

  const tabs: { id: DetailTab; label: string }[] = [
    { id: "request", label: t("usageLog.detail.request") },
    { id: "responseRaw", label: t("usageLog.detail.responseRaw") },
    { id: "responseFormatted", label: t("usageLog.detail.responseFormatted") },
  ]

  const emptyText =
    tab === "request" ? t("usageLog.detail.noRequest") : t("usageLog.detail.noResponse")

  return (
    <Dialog
      open
      onOpenChange={(open) => {
        if (!open) onClose()
      }}
    >
      <DialogContent className="flex max-h-[85vh] flex-col gap-3 sm:max-w-3xl">
        <DialogHeader>
          <DialogTitle>
            {t("usageLog.detail.title")} #{logId}
          </DialogTitle>
          <DialogDescription>
            {detail
              ? `${formatLocalTime(detail.started_at)} · ${detail.provider} · ${detail.model}`
              : t("usageLog.loading")}
            {detail && (
              <span
                className={`ml-1.5 inline-flex rounded px-1.5 py-0.5 text-[10px] font-medium ${
                  detail.stream === 1
                    ? "bg-sky-500/15 text-sky-600"
                    : "bg-muted text-muted-foreground"
                }`}
              >
                {detail.stream === 1
                  ? t("usageLog.streamBadge")
                  : t("usageLog.nonStreamBadge")}
              </span>
            )}
          </DialogDescription>
        </DialogHeader>

        {loading && (
          <div className="py-6 text-center text-xs text-muted-foreground">
            {t("usageLog.loading")}
          </div>
        )}

        {!loading && error && (
          <div className="rounded-md border border-red-500/30 bg-red-500/10 px-3 py-2 text-xs text-red-600">
            {t("usageLog.loadFailed")}: {error}
          </div>
        )}

        {!loading && !error && detail && (
          <>
            <div className="grid grid-cols-2 gap-x-4 gap-y-1.5 rounded-md border bg-muted/30 px-3 py-2 text-xs sm:grid-cols-4">
              <MetaItem
                label={t("usageLog.columns.source")}
                value={t(`usageLog.sources.${detail.source}`, { defaultValue: detail.source })}
              />
              <MetaItem
                label={t("usageLog.status")}
                value={t(`usageLog.statuses.${detail.status}`, { defaultValue: detail.status })}
              />
              <MetaItem
                label={t("usageLog.columns.duration")}
                value={formatDurationCell(detail.duration_ms)}
              />
              <MetaItem
                label={t("usageLog.columns.firstToken")}
                value={formatDurationCell(detail.first_token_ms)}
              />
              <MetaItem
                label={t("usageLog.columns.inputTokens")}
                value={formatTokens(detail.input_tokens, detail.token_source)}
              />
              <MetaItem
                label={t("usageLog.columns.outputTokens")}
                value={formatTokens(detail.output_tokens, detail.token_source)}
              />
              <MetaItem label="Provider" value={detail.provider} />
              <MetaItem label={t("usageLog.columns.model")} value={detail.model} />
            </div>

            {detail.error && (
              <div className="rounded-md border border-red-500/30 bg-red-500/10 px-3 py-2 text-xs text-red-600">
                <span className="font-medium">{t("usageLog.detail.error")}: </span>
                {detail.error}
              </div>
            )}

            <div className="flex items-center justify-between gap-2">
              <div className="flex gap-1 rounded-md bg-muted p-1">
                {tabs.map((item) => (
                  <button
                    key={item.id}
                    type="button"
                    onClick={() => setTab(item.id)}
                    className={`rounded px-2.5 py-1 text-xs transition-colors ${
                      tab === item.id
                        ? "bg-background text-foreground shadow-sm"
                        : "text-muted-foreground hover:text-foreground"
                    }`}
                  >
                    {item.label}
                  </button>
                ))}
              </div>
              <Button
                variant="outline"
                size="sm"
                onClick={handleCopy}
                disabled={!content}
              >
                {copied ? <Check className="h-3.5 w-3.5" /> : <Copy className="h-3.5 w-3.5" />}
                {copied ? t("usageLog.detail.copied") : t("usageLog.detail.copy")}
              </Button>
            </div>

            <div className="min-h-0 flex-1 overflow-auto rounded-md border bg-muted/20">
              {content ? (
                <pre className="whitespace-pre-wrap break-all p-3 font-mono text-[11px] leading-relaxed">
                  {content}
                </pre>
              ) : (
                <div className="p-3 text-xs text-muted-foreground">{emptyText}</div>
              )}
            </div>
          </>
        )}
      </DialogContent>
    </Dialog>
  )
}

function MetaItem({ label, value }: { label: string; value: string }) {
  return (
    <div className="min-w-0">
      <div className="text-[10px] uppercase tracking-wide text-muted-foreground">{label}</div>
      <div className="truncate font-medium" title={value}>
        {value || "-"}
      </div>
    </div>
  )
}
