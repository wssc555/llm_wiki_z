import { useEffect, useState } from "react"
import { FolderOpen, Plus, Clock, X, Languages, Upload, Loader2, Settings2 } from "lucide-react"
import { Button } from "@/components/ui/button"
import {
  Select,
  SelectTrigger,
  SelectValue,
  SelectPortal,
  SelectPositioner,
  SelectPopup,
  SelectItem,
  SelectItemText,
} from "@/components/ui/select"
import { getRecentProjects, removeFromRecentProjects, saveLanguage } from "@/lib/project-store"
import { UI_LANGUAGES } from "@/lib/ui-languages"
import type { WikiProject } from "@/types/wiki"
import { useTranslation } from "react-i18next"
import { useConfigImport } from "@/hooks/use-config-import"

interface WelcomeScreenProps {
  onCreateProject: () => void
  onOpenProject: () => void
  /** Import a `.llmwiki.zip` archive (Settings → Maintenance export format). */
  onImportProject: () => Promise<void>
  onSelectProject: (project: WikiProject) => void
}

export function WelcomeScreen({
  onCreateProject,
  onOpenProject,
  onImportProject,
  onSelectProject,
}: WelcomeScreenProps) {
  const { t, i18n } = useTranslation()
  const [recentProjects, setRecentProjects] = useState<WikiProject[]>([])
  const [importing, setImporting] = useState(false)
  const { importConfig, busy: importingConfig } = useConfigImport()

  async function handleImportProject() {
    if (importing) return
    setImporting(true)
    try {
      await onImportProject()
    } finally {
      setImporting(false)
    }
  }

  useEffect(() => {
    getRecentProjects().then(setRecentProjects).catch(() => {})
  }, [])

  async function handleLanguageChange(lang: string) {
    await i18n.changeLanguage(lang)
    await saveLanguage(lang).catch(() => {})
  }

  async function handleRemoveRecent(e: React.MouseEvent, path: string) {
    e.stopPropagation()
    await removeFromRecentProjects(path)
    const updated = await getRecentProjects()
    setRecentProjects(updated)
  }

  const currentLang =
    UI_LANGUAGES.find(
      (l) => i18n.language === l.value || i18n.language.startsWith(`${l.value}-`),
    )?.value ?? UI_LANGUAGES[0].value

  return (
    <div className="relative flex h-full items-center justify-center bg-background">
      <div className="absolute right-4 top-4 flex items-center gap-2">
        <Languages className="h-4 w-4 text-muted-foreground" aria-hidden />
        <Select
          value={currentLang}
          onValueChange={(value) => handleLanguageChange(String(value))}
          items={UI_LANGUAGES}
        >
          <SelectTrigger className="w-28">
            <SelectValue />
          </SelectTrigger>
          <SelectPortal>
            <SelectPositioner align="end">
              <SelectPopup>
                {UI_LANGUAGES.map((l) => (
                  <SelectItem key={l.value} value={l.value}>
                    <SelectItemText>{l.label}</SelectItemText>
                  </SelectItem>
                ))}
              </SelectPopup>
            </SelectPositioner>
          </SelectPortal>
        </Select>
      </div>
      <div className="flex flex-col items-center gap-8 px-4">
        <div className="text-center">
          <h1 className="text-3xl font-bold">{t("app.title")}</h1>
          <p className="mt-2 text-muted-foreground">
            {t("app.subtitle")}
          </p>
        </div>

        <div className="flex flex-wrap justify-center gap-3">
          <Button onClick={onCreateProject}>
            <Plus className="mr-2 h-4 w-4" />
            {t("welcome.newProject")}
          </Button>
          <Button variant="outline" onClick={onOpenProject}>
            <FolderOpen className="mr-2 h-4 w-4" />
            {t("welcome.openProject")}
          </Button>
          <Button
            variant="outline"
            onClick={() => void handleImportProject()}
            disabled={importing}
          >
            {importing ? (
              <Loader2 className="mr-2 h-4 w-4 animate-spin" />
            ) : (
              <Upload className="mr-2 h-4 w-4" />
            )}
            {t("welcome.importProject")}
          </Button>
          <Button
            variant="outline"
            onClick={() => void importConfig()}
            disabled={importingConfig}
          >
            {importingConfig ? (
              <Loader2 className="mr-2 h-4 w-4 animate-spin" />
            ) : (
              <Settings2 className="mr-2 h-4 w-4" />
            )}
            {t("welcome.importConfig")}
          </Button>
        </div>

        {recentProjects.length > 0 && (
          <div className="w-full max-w-md">
            <div className="mb-2 flex items-center gap-2 text-sm text-muted-foreground">
              <Clock className="h-3.5 w-3.5" />
              {t("welcome.recentProjects")}
            </div>
            <div className="rounded-lg border">
              {recentProjects.map((proj) => (
                <button
                  key={proj.path}
                  onClick={() => onSelectProject(proj)}
                  className="group flex w-full items-center justify-between border-b px-4 py-3 text-left transition-colors last:border-b-0 hover:bg-accent"
                >
                  <div className="min-w-0 flex-1">
                    <div className="truncate text-sm font-medium">{proj.name}</div>
                    <div className="truncate text-xs text-muted-foreground">
                      {proj.path}
                    </div>
                  </div>
                  <div
                    role="button"
                    tabIndex={0}
                    onClick={(e) => handleRemoveRecent(e, proj.path)}
                    onKeyDown={(e) => {
                      if (e.key === "Enter") handleRemoveRecent(e as unknown as React.MouseEvent, proj.path)
                    }}
                    className="ml-2 shrink-0 rounded p-1 opacity-0 transition-opacity hover:bg-destructive/10 group-hover:opacity-100"
                  >
                    <X className="h-3.5 w-3.5 text-muted-foreground" />
                  </div>
                </button>
              ))}
            </div>
          </div>
        )}
      </div>
    </div>
  )
}
