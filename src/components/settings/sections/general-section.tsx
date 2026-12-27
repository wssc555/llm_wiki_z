import { useCallback, useEffect, useRef } from "react"
import { useTranslation } from "react-i18next"
import { Label } from "@/components/ui/label"
import { useWikiStore, type CloseBehavior, type GeneralConfig } from "@/stores/wiki-store"
import {
  MAX_REVIEW_REBUILD_CONCURRENCY,
  MAX_USER_CONCURRENCY,
  MIN_USER_CONCURRENCY,
  clampReviewRebuildConcurrency,
  clampUserConcurrency,
} from "@/lib/concurrency-limits"
import { setIngestWorkerLimit } from "@/lib/ingest-queue"
import type { SettingsDraft, DraftSetter } from "../settings-types"

interface Props {
  draft: SettingsDraft
  setDraft: DraftSetter
}

const CLOSE_BEHAVIORS: Array<{ value: CloseBehavior; labelKey: string; hintKey: string }> = [
  {
    value: "ask",
    labelKey: "settings.sections.general.closeAsk",
    hintKey: "settings.sections.general.closeAskHint",
  },
  {
    value: "minimize",
    labelKey: "settings.sections.general.closeMinimize",
    hintKey: "settings.sections.general.closeMinimizeHint",
  },
  {
    value: "exit",
    labelKey: "settings.sections.general.closeExit",
    hintKey: "settings.sections.general.closeExitHint",
  },
]

/** Disk write delay for the live concurrency inputs (per keystroke would hit
 *  `/state` on every digit). */
const PERSIST_DELAY_MS = 250

/**
 * Settings → General.
 *
 * Two blocks with deliberately different save semantics (design doc 需求 5 /
 * Q13):
 *  - "When closing the window" is a draft field — it is only applied by the
 *    global Save bar.
 *  - Concurrency is self-managed: it writes the store, drives the live ingest
 *    worker limit and persists on its own, so it takes effect without Save
 *    and is never reverted by the draft resync.
 */
export function GeneralSection({ draft, setDraft }: Props) {
  const { t } = useTranslation()
  const generalConfig = useWikiStore((s) => s.generalConfig)
  const persistTimer = useRef<ReturnType<typeof setTimeout> | null>(null)

  const flushPersist = useCallback(() => {
    if (persistTimer.current === null) return
    clearTimeout(persistTimer.current)
    persistTimer.current = null
    const snapshot = useWikiStore.getState().generalConfig
    void import("@/lib/project-store")
      .then(({ saveGeneralConfig }) => saveGeneralConfig(snapshot))
      .catch((err) => console.warn("[general] failed to persist concurrency:", err))
  }, [])

  // Never lose the last keystroke when the user leaves the view.
  useEffect(() => () => flushPersist(), [flushPersist])

  const updateConcurrency = useCallback((patch: Partial<GeneralConfig>) => {
    const store = useWikiStore.getState()
    const next: GeneralConfig = { ...store.generalConfig, ...patch }
    store.setGeneralConfig(next)
    // Ingest concurrency has a live consumer: the queue's worker gate reads
    // `workerLimit` on every scheduling round, so this is instant.
    if (patch.ingestConcurrency !== undefined) setIngestWorkerLimit(patch.ingestConcurrency)
    if (persistTimer.current !== null) clearTimeout(persistTimer.current)
    persistTimer.current = setTimeout(flushPersist, PERSIST_DELAY_MS)
  }, [flushPersist])

  const concurrencyInput = (
    key: "parsingConcurrency" | "ingestConcurrency" | "reviewRebuildConcurrency",
    labelKey: string,
    hintKey: string,
  ) => {
    const max = key === "reviewRebuildConcurrency" ? MAX_REVIEW_REBUILD_CONCURRENCY : MAX_USER_CONCURRENCY
    const clamp = key === "reviewRebuildConcurrency" ? clampReviewRebuildConcurrency : clampUserConcurrency
    return (
      <label className="block space-y-1.5">
        <span className="text-sm font-semibold">{t(labelKey)}</span>
        <input
          type="number"
          min={MIN_USER_CONCURRENCY}
          max={max}
          value={generalConfig[key]}
          onChange={(event) => {
            const parsed = Number(event.target.value)
            // An empty/garbage field keeps the previous value instead of
            // snapping to 1 mid-typing.
            if (!Number.isFinite(parsed) || parsed === 0) return
            updateConcurrency({ [key]: clamp(parsed) } as Partial<GeneralConfig>)
          }}
          className="w-24 rounded-md border border-input bg-background px-2 py-1 text-sm"
        />
        <p className="text-xs leading-relaxed text-muted-foreground">{t(hintKey)}</p>
      </label>
    )
  }

  return (
    <div className="space-y-6">
      <div>
        <h2 className="text-xl font-semibold">
          {t("settings.sections.general.title", { defaultValue: "General" })}
        </h2>
        <p className="mt-1 text-sm text-muted-foreground">
          {t("settings.sections.general.description", {
            defaultValue: "Startup and window behavior for the desktop app.",
          })}
        </p>
      </div>

      <div className="space-y-2">
        <Label>{t("settings.sections.general.closeBehavior", { defaultValue: "When closing the window" })}</Label>
        <div className="grid gap-2">
          {CLOSE_BEHAVIORS.map((option) => {
            const active = draft.closeBehavior === option.value
            return (
              <button
                key={option.value}
                type="button"
                onClick={() => setDraft("closeBehavior", option.value)}
                className={`rounded-md border px-3 py-2 text-left text-sm transition-colors ${
                  active
                    ? "border-primary bg-primary/10 text-foreground ring-1 ring-primary/30"
                    : "border-border hover:bg-accent"
                }`}
              >
                <span className="font-medium">{t(option.labelKey)}</span>
                <span className="mt-0.5 block text-xs text-muted-foreground">
                  {t(option.hintKey)}
                </span>
              </button>
            )
          })}
        </div>
        <p className="text-xs text-muted-foreground">
          {t("settings.sections.general.closeBehaviorHint", {
            defaultValue: "This setting applies when you click the title-bar close button. The tray menu can still quit the app directly.",
          })}
        </p>
      </div>

      {/* Immediate-effect block: never part of the draft / Save bar. */}
      <div className="space-y-4 rounded-lg border border-border/60 bg-muted/20 p-4">
        <div>
          <h3 className="text-sm font-semibold">
            {t("settings.sections.general.concurrencyTitle", { defaultValue: "Concurrency" })}
          </h3>
          <p className="mt-1 text-xs leading-relaxed text-muted-foreground">
            {t("settings.sections.general.concurrencyHint", {
              defaultValue: "Concurrency applies immediately — no Save needed.",
            })}
          </p>
        </div>
        {concurrencyInput(
          "parsingConcurrency",
          "settings.sections.general.parsingConcurrency",
          "settings.sections.general.parsingConcurrencyDescription",
        )}
        {concurrencyInput(
          "ingestConcurrency",
          "settings.sections.general.ingestConcurrency",
          "settings.sections.general.ingestConcurrencyDescription",
        )}
        {concurrencyInput(
          "reviewRebuildConcurrency",
          "settings.sections.general.reviewRebuildConcurrency",
          "settings.sections.general.reviewRebuildConcurrencyDescription",
        )}
      </div>
    </div>
  )
}
