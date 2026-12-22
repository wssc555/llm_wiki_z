import { useCallback, useState } from "react"
import { useTranslation } from "react-i18next"
import { useAppDialog } from "@/stores/app-dialog-store"
import { pickLocalFile } from "@/lib/pick-local-file"
import {
  applyImportedConfig,
  describeConfigGroups,
  parseConfigFile,
  type ParseConfigFileResult,
} from "@/lib/config-transfer"

const T = "settings.sections.maintenance.appConfig"

/**
 * Shared "import application config" flow used by Settings → Maintenance and
 * the Welcome screen. Keeps the parse / confirm / apply / reload sequence in
 * one place so both entry points behave identically.
 */
export function useConfigImport() {
  const { t } = useTranslation()
  const appDialog = useAppDialog()
  const [busy, setBusy] = useState(false)
  const [status, setStatus] = useState<string | null>(null)

  const describeImportError = useCallback(
    (result: ParseConfigFileResult) => {
      switch (result.error) {
        case "invalid-json":
          return t(`${T}.importErrors.invalidJson`)
        case "unsupported-version":
          return t(`${T}.importErrors.unsupportedVersion`)
        case "no-config-keys":
          return t(`${T}.importErrors.noConfigKeys`)
        case "invalid-config":
        default:
          return result.key
            ? t(`${T}.importErrors.invalidConfigKey`, { key: result.key })
            : t(`${T}.importErrors.invalidConfig`)
      }
    },
    [t],
  )

  const importConfig = useCallback(async () => {
    if (busy) return
    const file = await pickLocalFile(".json,application/json")
    if (!file) return
    setStatus(null)

    const parsed = parseConfigFile(await file.text())
    if (!parsed.ok || !parsed.config) {
      await appDialog.alert({ message: describeImportError(parsed) })
      return
    }

    const scope = describeConfigGroups(Object.keys(parsed.config))
      .map(({ group, keys }) =>
        t(`${T}.groupCount`, {
          group: t(`${T}.groups.${group}`),
          count: keys.length,
        }),
      )
      .join(", ")
    const confirmed = await appDialog.confirm({
      message: t(`${T}.importConfirm`, { scope }),
      variant: "destructive",
    })
    if (!confirmed) return

    setBusy(true)
    try {
      const result = await applyImportedConfig(parsed.config)
      if (result.failed.length > 0) {
        const failedList = result.failed
          .map(({ key, error }) => `${key}: ${error}`)
          .join("\n")
        await appDialog.alert({
          message: t(`${T}.importPartial`, {
            applied: result.applied.length,
            failed: failedList,
          }),
        })
      }
      if (result.applied.length === 0) {
        if (result.failed.length === 0) {
          setStatus(t(`${T}.importNothing`))
        }
        return
      }
      const reload = await appDialog.confirm({
        message: t(`${T}.importReloadConfirm`),
      })
      if (reload) window.location.reload()
    } catch (error) {
      await appDialog.alert({
        message: t(`${T}.importFailed`, {
          error: error instanceof Error ? error.message : String(error),
        }),
      })
    } finally {
      setBusy(false)
    }
  }, [appDialog, busy, describeImportError, t])

  return { importConfig, busy, setBusy, status, setStatus }
}
