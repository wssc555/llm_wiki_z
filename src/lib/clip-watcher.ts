import { useWikiStore } from "@/stores/wiki-store"
import { enqueueIngest } from "./ingest-queue"
import { hasUsableLlm } from "@/lib/has-usable-llm"
import { refreshProjectFileTree } from "@/lib/project-file-tree-refresh"
import { apiUrl, authHeaders } from "@/lib/transport/runtime"

const POLL_INTERVAL = 10_000 // Check every 10 seconds while the tab is visible
const HIDDEN_RETRY_MS = 1_000 // Retry while hidden so polling resumes promptly
let timerId: ReturnType<typeof setTimeout> | null = null

async function pollForClips(): Promise<void> {
  try {
    // Poll through the main service (same origin as the WebUI) instead of
    // the clip bridge's own port 19827. Remote deployments do not publish
    // that port, so a direct fetch hangs forever as a pending request. The
    // main service exposes /api/v1/clips/pending backed by the same in-process
    // queue. apiUrl() also appends the auth token, so the bridge's token guard
    // is satisfied at the API layer.
    const res = await fetch(apiUrl("/clips/pending"), {
      method: "GET",
      headers: authHeaders(),
    })
    const data = await res.json()

    if (!data.ok || !data.clips || data.clips.length === 0) return

    const store = useWikiStore.getState()
    const project = store.project

    for (const clip of data.clips) {
      const clipProjectPath: string = clip.projectPath
      const clipFilePath: string = clip.filePath

      // Refresh file tree if clip is for current project
      if (project && clipProjectPath === project.path) {
        await refreshProjectFileTree(project.path, { projectId: project.id })

        // Enqueue (not auto-ingest directly) so the task lands in the
        // persisted queue, shows up in the activity panel, and survives
        // a UI refresh. Same path used by file imports from sources-view.
        // Pass the project's stable UUID — the queue looks up the
        // current filesystem path from the registry at run time.
        if (hasUsableLlm(store.llmConfig)) {
          enqueueIngest(project.id, clipFilePath).catch((err) => {
            console.error("Failed to enqueue web clip:", err)
          })
        }
      }
    }
  } catch {
    // Server not running or network error — silently ignore
  }
}

function scheduleNext(delay: number): void {
  timerId = setTimeout(tick, delay)
}

function tick(): void {
  if (typeof document !== "undefined" && document.hidden) {
    // A hidden tab has nobody watching for clips; clips stay queued on the
    // server and are picked up right after the tab becomes visible again.
    scheduleNext(HIDDEN_RETRY_MS)
    return
  }
  if (!useWikiStore.getState().project) {
    // No project open — a clip would stay pending anyway, so skip the request.
    scheduleNext(POLL_INTERVAL)
    return
  }
  void pollForClips().finally(() => scheduleNext(POLL_INTERVAL))
}

/**
 * Start polling the clip server for new web clips.
 * When a clip is detected, triggers auto-ingest and refreshes the file tree.
 */
export function startClipWatcher() {
  if (timerId) return // Already running
  tick()
}

export function stopClipWatcher() {
  if (timerId) {
    clearTimeout(timerId)
    timerId = null
  }
}
