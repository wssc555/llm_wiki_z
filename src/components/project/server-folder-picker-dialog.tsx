import { useCallback, useEffect, useRef, useState } from "react"
import { useTranslation } from "react-i18next"
import {
  Dialog,
  DialogContent,
  DialogHeader,
  DialogTitle,
  DialogFooter,
} from "@/components/ui/dialog"
import { Button } from "@/components/ui/button"
import { Input } from "@/components/ui/input"
import {
  listServerDirectories,
  type ServerDirectoryListing,
} from "@/lib/transport"
import {
  registerServerFolderPicker,
  type FolderPickerRequest,
} from "@/lib/server-folder-picker"
import { ArrowUp, ChevronRight, Folder, Loader2 } from "lucide-react"

interface PendingRequest {
  request: FolderPickerRequest
  resolve: (path: string | null) => void
}

/**
 * Browser-side folder picker for the server filesystem.
 *
 * The native picker (`POST /dialog/directory`, tkinter) is unavailable on
 * headless/cloud installs, so `openDialog` falls back to this dialog: it
 * navigates directories via `GET /dialog/directories` and also accepts a
 * manually typed path (the original error's own suggestion). The component
 * mounts once in App and self-registers with the transport bridge; the
 * native picker still wins whenever tkinter works.
 */
export function ServerFolderPickerDialog() {
  const { t } = useTranslation()
  const [pending, setPending] = useState<PendingRequest | null>(null)
  const [pathInput, setPathInput] = useState("")
  const [listing, setListing] = useState<ServerDirectoryListing | null>(null)
  const [loading, setLoading] = useState(false)
  const [error, setError] = useState<string | null>(null)
  const requestSeq = useRef(0)

  useEffect(() => {
    registerServerFolderPicker((request) =>
      new Promise<string | null>((resolve) => {
        setPending({ request, resolve })
      }),
    )
    return () => registerServerFolderPicker(null)
  }, [])

  const load = useCallback(async (path: string) => {
    const seq = ++requestSeq.current
    setLoading(true)
    setError(null)
    try {
      const data = await listServerDirectories(path)
      if (seq !== requestSeq.current) return
      setListing(data)
      setPathInput(data.path)
    } catch (err) {
      if (seq !== requestSeq.current) return
      setError(err instanceof Error ? err.message : String(err))
    } finally {
      if (seq === requestSeq.current) setLoading(false)
    }
  }, [])

  // Fresh listing for every request: the caller's initialDir may be stale
  // (deleted/moved since it was last used), so always resolve from "" or
  // from the requested start path via the server.
  useEffect(() => {
    if (!pending) return
    setListing(null)
    setError(null)
    void load(pending.request.initialDir ?? "")
  }, [pending, load])

  function finish(path: string | null) {
    pending?.resolve(path)
    setPending(null)
    setListing(null)
    setError(null)
  }

  const canSelect = !loading && listing !== null

  return (
    <Dialog
      open={pending !== null}
      onOpenChange={(open) => {
        if (!open) finish(null)
      }}
    >
      <DialogContent className="grid max-h-[calc(100vh-1rem)] w-[calc(100vw-1rem)] max-w-lg grid-rows-[auto_minmax(0,1fr)_auto] gap-0 overflow-hidden p-0 sm:max-h-[calc(100vh-2rem)] sm:w-full sm:max-w-lg">
        <DialogHeader className="shrink-0 border-b px-4 py-3 pr-12 sm:px-6 sm:py-4">
          <DialogTitle>
            {pending?.request.title || t("folderPicker.title")}
          </DialogTitle>
        </DialogHeader>
        <div className="min-h-0 overscroll-contain overflow-y-auto px-4 py-4 [scrollbar-gutter:stable] sm:px-6">
          <div className="flex flex-col gap-3">
            <div className="flex gap-2">
              <Input
                value={pathInput}
                onChange={(e) => setPathInput(e.target.value)}
                onKeyDown={(e) => {
                  if (e.key === "Enter") {
                    e.preventDefault()
                    void load(pathInput.trim())
                  }
                }}
                placeholder={t("folderPicker.pathPlaceholder")}
                className="min-w-0 flex-1 font-mono text-xs"
                aria-label={t("folderPicker.pathPlaceholder")}
              />
              <Button
                variant="outline"
                size="sm"
                type="button"
                disabled={loading || !pathInput.trim()}
                onClick={() => void load(pathInput.trim())}
              >
                {t("folderPicker.go")}
              </Button>
              <Button
                variant="outline"
                size="icon"
                type="button"
                disabled={loading || !listing?.parent}
                onClick={() => listing?.parent && void load(listing.parent)}
                aria-label={t("folderPicker.up")}
                title={t("folderPicker.up")}
              >
                <ArrowUp className="h-4 w-4" />
              </Button>
            </div>
            <div className="min-h-32 rounded-md border border-border/60">
              {loading ? (
                <div className="flex items-center justify-center gap-2 py-8 text-sm text-muted-foreground">
                  <Loader2 className="h-4 w-4 animate-spin" />
                  {t("folderPicker.loading")}
                </div>
              ) : error ? (
                <div className="px-3 py-6 text-center text-sm text-destructive">
                  {error}
                </div>
              ) : listing && listing.directories.length > 0 ? (
                <ul className="max-h-64 overflow-y-auto py-1">
                  {listing.directories.map((entry) => (
                    <li key={entry.path}>
                      <button
                        type="button"
                        onClick={() => void load(entry.path)}
                        className="group flex w-full items-center gap-2 px-3 py-1.5 text-left text-sm transition-colors hover:bg-accent"
                      >
                        <Folder className="h-4 w-4 shrink-0 text-muted-foreground" />
                        <span className="min-w-0 flex-1 truncate">{entry.name}</span>
                        <ChevronRight className="h-3.5 w-3.5 shrink-0 text-muted-foreground opacity-0 group-hover:opacity-100" />
                      </button>
                    </li>
                  ))}
                </ul>
              ) : (
                <div className="px-3 py-6 text-center text-sm text-muted-foreground">
                  {t("folderPicker.empty")}
                </div>
              )}
            </div>
          </div>
        </div>
        <DialogFooter className="mx-0 mb-0 shrink-0 flex-col gap-2 rounded-none border-t bg-background px-4 py-3 sm:flex-row sm:items-center sm:px-6">
          <div className="min-h-5 min-w-0 flex-1 break-words text-left text-xs text-destructive sm:text-sm">
            {error ?? ""}
          </div>
          <div className="flex shrink-0 justify-end gap-2">
            <Button variant="outline" onClick={() => finish(null)}>
              {t("folderPicker.cancel")}
            </Button>
            <Button
              disabled={!canSelect}
              onClick={() => finish(listing?.path ?? null)}
            >
              {t("folderPicker.select")}
            </Button>
          </div>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  )
}
