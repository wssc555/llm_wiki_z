/**
 * Browser implementation of the transport capabilities.
 *
 * Everything here talks to the Python headless service over HTTP/SSE.
 * Commands without a server route raise {@link WebUiUnsupportedError} instead
 * of failing silently, so gaps are visible rather than mysterious.
 */

import { apiBase, apiPath, apiToken, apiUrl, authHeaders, WebUiUnsupportedError } from "./runtime"
import { notifyAuthRecheck, notifyUnauthorized } from "@/stores/auth-store"
import {
  reportEventSourceConnecting,
  reportEventSourceError,
  reportEventSourceOpened,
  reportEventSourceReset,
} from "@/lib/backend-connection"
import { requestServerFolderPicker } from "@/lib/server-folder-picker"
import { isNotFound } from "@/lib/http-errors"

type Args = Record<string, unknown> | undefined

// ── HTTP helpers ──────────────────────────────────────────────────────────

async function request(path: string, init: RequestInit = {}): Promise<Response> {
  const response = await fetch(`${apiBase()}${path}`, {
    ...init,
    headers: { ...authHeaders(), ...(init.headers ?? {}) },
  })
  // Session expired / auth.json reset: drop the stale token and let the gate
  // re-check. Auth endpoints manage their own 401 (wrong password) and must
  // not trigger a global invalidation loop.
  if (response.status === 401 && !path.startsWith("/auth/")) {
    notifyUnauthorized()
  }
  if (!response.ok) {
    const message = await readErrorMessage(response)
    // Carry the HTTP status on the error so callers (e.g. `isNotFound`) can
    // distinguish e.g. a 404 from a 401 without parsing the message text.
    throw Object.assign(new Error(message), { status: response.status })
  }
  return response
}

async function readErrorMessage(response: Response): Promise<string> {
  const text = await response.text().catch(() => "")
  if (!text) return `${response.status} ${response.statusText}`.trim()
  try {
    const parsed = JSON.parse(text) as { error?: string; message?: string }
    return parsed.error ?? parsed.message ?? text
  } catch {
    return text
  }
}

export async function requestJson<T>(path: string, init: RequestInit = {}): Promise<T> {
  const response = await request(path, init)
  return (await response.json()) as T
}

async function postJson<T>(path: string, body: unknown): Promise<T> {
  return requestJson<T>(path, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body ?? {}),
  })
}

function projectSegment(args: Args): string {
  const raw =
    (args?.projectId as string | undefined) ??
    (args?.projectPath as string | undefined) ??
    (args?.project_path as string | undefined) ??
    "current"
  return encodeURIComponent(raw)
}

// ── invoke ────────────────────────────────────────────────────────────────

/**
 * Command router. Each entry mirrors one `#[tauri::command]` the desktop build
 * exposes; the HTTP shape is the REST equivalent.
 */
export async function invoke<T>(command: string, args?: Args): Promise<T> {
  const params = (args ?? {}) as Record<string, unknown>
  switch (command) {
    // ── Filesystem ────────────────────────────────────────────────────────
    case "read_file": {
      const response = await request(
        apiPath("/fs/text", {
          path: String(params.path),
          extractImages: params.extractImages === true,
          // Scopes the server-side preprocessing cache to one PDF engine.
          engine: params.engine ? String(params.engine) : undefined,
        }),
      )
      return (await response.text()) as T
    }
    case "write_file":
      await request(apiPath("/fs/text", { path: String(params.path) }), {
        method: "POST",
        headers: { "Content-Type": "text/plain; charset=utf-8" },
        body: String(params.contents ?? ""),
      })
      return undefined as T
    case "write_file_atomic":
      await request(apiPath("/fs/text", { path: String(params.path), atomic: true }), {
        method: "POST",
        headers: { "Content-Type": "text/plain; charset=utf-8" },
        body: String(params.contents ?? ""),
      })
      return undefined as T
    case "write_file_base64":
      await request(apiPath("/fs/text", { path: String(params.path), encoding: "base64" }), {
        method: "POST",
        headers: { "Content-Type": "text/plain; charset=utf-8" },
        body: String(params.base64 ?? ""),
      })
      return undefined as T
    case "read_file_as_base64":
      return requestJson<T>(apiPath("/fs/base64", { path: String(params.path) }))
    case "list_directory": {
      return requestJson<T>(
        apiPath("/fs/list", {
          path: String(params.path),
          includeHidden: params.includeHidden === true,
          maxDepth: typeof params.maxDepth === "number" ? params.maxDepth : undefined,
        }),
      )
    }
    case "create_directory":
      await postJson("/fs/dir", { path: String(params.path) })
      return undefined as T
    case "copy_file":
      await postJson("/fs/copy", {
        source: String(params.source),
        destination: String(params.destination),
      })
      return undefined as T
    // Folder import reads the folder the user picked in the native dialog,
    // which the /fs bridge rejects ("Path is outside every known project");
    // these two go through the dedicated import endpoints instead.
    case "list_external_tree": {
      const body = await requestJson<{ ok: boolean; nodes: T }>(
        apiPath("/import-source/tree", {
          path: String(params.path),
          maxDepth: typeof params.maxDepth === "number" ? params.maxDepth : undefined,
        }),
      )
      return body.nodes
    }
    case "import_source_folder_files": {
      const body = await postJson<{
        ok: boolean
        imported: string[]
        skipped: Array<{ name: string; reason: string; detail?: string }>
      }>(
        `/projects/${projectSegment(args)}/sources/import-folder`,
        {
          sourceFolder: String(params.sourceFolder ?? ""),
          folderName: String(params.folderName ?? ""),
          files: Array.isArray(params.files) ? params.files.map(String) : [],
        },
      )
      return {
        imported: body.imported ?? [],
        skipped: body.skipped ?? [],
      } as T
    }
    case "copy_directory":
      await postJson("/fs/copy", {
        source: String(params.source),
        destination: String(params.destination),
        recursive: true,
      })
      return undefined as T
    case "delete_file":
      await request(apiPath("/fs", { path: String(params.path) }), { method: "DELETE" })
      return undefined as T
    case "preprocess_file": {
      const signal = params.signal instanceof AbortSignal ? params.signal : undefined
      const response = await request(apiPath("/fs/preprocess", { path: String(params.path) }), {
        method: "POST",
        signal,
      })
      return (await response.text()) as T
    }
    case "file_exists": {
      try {
        await requestJson(apiPath("/fs/stat", { path: String(params.path) }))
        return true as T
      } catch (err) {
        if (isNotFound(err)) return false as T
        throw err
      }
    }
    case "get_file_size":
      return (await requestJson<{ size: number }>(apiPath("/fs/stat", { path: String(params.path) })))
        .size as T
    case "get_file_modified_time":
      return (
        await requestJson<{ modified: number }>(apiPath("/fs/stat", { path: String(params.path) }))
      ).modified as T
    case "get_file_md5":
      return (
        await requestJson<{ md5: string | null }>(
          apiPath("/fs/stat", { path: String(params.path), md5: true }),
        )
      ).md5 as T

    // ── Projects ──────────────────────────────────────────────────────────
    case "open_project":
      return (
        await postJson<{ project: T }>("/projects/open", { path: String(params.path) })
      ).project
    case "create_project":
      return (
        await postJson<{ project: T }>("/projects/create", {
          name: String(params.name),
          path: String(params.path),
        })
      ).project
    // One request for every wiki page head (frontmatter + first heading)
    // instead of one /fs/text call per file, which tripped the 120 req/s
    // rate limit on large projects during WebUI refresh.
    case "read_wiki_pages_index": {
      const body = await requestJson<{
        ok: boolean
        pages: Array<{ path: string; head: string; size?: number; mtimeNs?: number }>
      }>(`/projects/${projectSegment(args)}/wiki/pages-index`)
      return body.pages as T
    }
    case "graph_metadata": {
      const body = await requestJson<{
        ok: boolean
        files: Array<{ path: string; size: number | null; mtimeNs: number | null }>
      }>(`/projects/${projectSegment(args)}/graph/metadata`)
      return body.files as T
    }

    // ── Maintenance ───────────────────────────────────────────────────────
    // Desktop parity for Settings → Maintenance. Export/import use the
    // dedicated helpers below (the browser owns the "save as" step), but the
    // rebuild command keeps the desktop invoke shape: { pages, groups }.
    case "rebuild_wiki_index": {
      const result = await postJson<{ ok: boolean; pages: number; groups: number }>(
        `/projects/${projectSegment(args)}/rebuild-index`,
        {},
      )
      return { pages: result.pages, groups: result.groups } as T
    }
    case "open_project_folder":
      await postJson("/dialog/open-folder", { path: String(params.path) })
      return undefined as T
    case "agent_list_skills":
      return requestJson<T>(
        apiPath("/skills", { path: String(params.projectPath ?? params.path ?? "") }),
      ).then((body) => {
        // Server answers { ok, skills[] }; the desktop command returned the
        // bare array, so unwrap to keep callers transport-agnostic.
        const payload = body as unknown as { ok?: boolean; skills?: T }
        return payload.skills !== undefined ? payload.skills : (body as T)
      })

    // ── File history ──────────────────────────────────────────────────────
    // Settings → Maintenance history card + editor version panel. Mirrors the
    // desktop commands over /projects/{id}/file-history/*.
    case "get_file_history_settings":
      return requestJson<{ settings: T }>(
        `/projects/${projectSegment(args)}/file-history/settings`,
      ).then((body) => body.settings)
    case "set_file_history_settings":
      return postJson<{ settings: T }>(
        `/projects/${projectSegment(args)}/file-history/settings`,
        { settings: params.settings },
      ).then((body) => body.settings)
    case "get_file_history_stats":
      return requestJson<{ stats: T }>(
        `/projects/${projectSegment(args)}/file-history/stats`,
      ).then((body) => body.stats)
    case "clear_file_history":
      await postJson(`/projects/${projectSegment(args)}/file-history/clear`, {})
      return undefined as T
    case "list_file_history":
      return requestJson<{ entries: T }>(
        apiPath(`/projects/${projectSegment(args)}/file-history/entries`, {
          path: String(params.filePath ?? ""),
        }),
      ).then((body) => body.entries)
    case "restore_file_history":
      return postJson<{ content: string }>(
        `/projects/${projectSegment(args)}/file-history/restore`,
        { path: String(params.filePath ?? ""), entryId: String(params.entryId ?? "") },
      ).then((body) => body.content as T)

    // ── Retrieval ─────────────────────────────────────────────────────────
    case "search_project": {
      const body = {
        query: String(params.query ?? ""),
        topK: params.topK,
        includeContent: params.includeContent,
        queryEmbedding: params.queryEmbedding,
      }
      return postJson<T>(`/projects/${projectSegment(args)}/search`, body)
    }

    // ── PDF parsing engines ─────────────────────────────────────────────
    case "pdf_parse":
      return postJson<T>(`/projects/${projectSegment(args)}/pdf-parse`, {
        engine: String(params.engine),
        sourcePath: String(params.sourcePath),
        options: params.options ?? {},
      })
    case "pdf_engines_status":
      return requestJson<T>("/pdf-engines/status")
    case "pdf_engine_download_models":
      return postJson<T>(
        `/pdf-engines/${encodeURIComponent(String(params.engine))}/models/download`,
        { source: String(params.source ?? "official") },
      )
    case "pdf_engine_model_progress":
      return requestJson<T>(
        `/pdf-engines/${encodeURIComponent(String(params.engine))}/models/progress`,
      )
    case "pdf_engine_cancel_download":
      return postJson<T>(
        `/pdf-engines/${encodeURIComponent(String(params.engine))}/models/cancel`,
        {},
      )

    // ── Embedding models + embedding fetch ───────────────────────────────
    case "embedding_models_status":
      return requestJson<T>("/embedding/models/status")
    case "embedding_model_download":
      return postJson<T>(
        `/embedding/models/${encodeURIComponent(String(params.model))}/download`,
        { source: String(params.source ?? "cn-mirror") },
      )
    case "embedding_model_progress":
      return requestJson<T>(
        `/embedding/models/${encodeURIComponent(String(params.model))}/progress`,
      )
    case "embedding_model_cancel":
      return postJson<T>(
        `/embedding/models/${encodeURIComponent(String(params.model))}/cancel`,
        {},
      )
    case "embedding_fetch": {
      const body = await postJson<{ embedding?: T }>("/embedding/fetch", {
        text: String(params.text ?? ""),
        cfg: params.cfg,
        maxRetries: params.maxRetries,
        role: params.role ?? "document",
      })
      return body.embedding as T
    }
    case "embedding_fetch_batch": {
      const body = await postJson<{ embeddings?: T }>("/embedding/fetch", {
        texts: Array.isArray(params.texts) ? params.texts.map(String) : [],
        cfg: params.cfg,
        role: params.role ?? "document",
      })
      return body.embeddings as T
    }

    // ── Vector store (WebUI parity for vector_* commands) ────────────────
    case "vector_upsert_chunks": {
      const body = await postJson<{ written?: number }>(
        `/projects/${projectSegment(params)}/vector/upsert-chunks`,
        { pageId: params.pageId, chunks: params.chunks },
      )
      return (body.written ?? 0) as T
    }
    case "vector_search_chunks": {
      const body = await postJson<{ results?: T }>(
        `/projects/${projectSegment(params)}/vector/search`,
        { queryEmbedding: params.queryEmbedding, topK: params.topK },
      )
      return (body.results ?? []) as T
    }
    case "vector_delete_page":
      await postJson(`/projects/${projectSegment(params)}/vector/delete-page`, {
        pageId: params.pageId,
      })
      return undefined as T
    case "vector_count_chunks": {
      const body = await requestJson<{ count?: number }>(
        `/projects/${projectSegment(params)}/vector/count`,
      )
      return (body.count ?? 0) as T
    }
    case "vector_index_stale": {
      const body = await requestJson<{ stale?: boolean }>(
        `/projects/${projectSegment(params)}/vector/index-stale`,
      )
      return (body.stale === true) as T
    }
    case "vector_legacy_row_count": {
      const body = await requestJson<{ count?: number }>(
        `/projects/${projectSegment(params)}/vector/legacy-count`,
      )
      return (body.count ?? 0) as T
    }
    case "vector_clear_chunks":
      await postJson(`/projects/${projectSegment(params)}/vector/clear`, {})
      return undefined as T
    case "vector_optimize_chunks":
      await postJson(`/projects/${projectSegment(params)}/vector/optimize`, {})
      return undefined as T
    case "vector_drop_legacy":
      await postJson(`/projects/${projectSegment(params)}/vector/drop-legacy`, {})
      return undefined as T

    // ── Agent chat ────────────────────────────────────────────────────────
    // The server accepts `{"request": {...}, "llmConfig": {...}}` so a
    // per-turn model override (changed but not yet saved) still applies.
    case "agent_start_turn":
      return postJson<T>(`/projects/${projectSegment(args)}/chat`, {
        request: params.request ?? {},
        llmConfig: params.llmConfig,
      })
    case "agent_cancel_turn":
      return postJson<T>(
        `/projects/${projectSegment(args)}/chat/${encodeURIComponent(String(params.sessionId ?? ""))}/cancel`,
        {},
      )
    case "agent_start_turn_stream":
      return streamAgentTurn(String(params.projectId ?? "current"), params) as Promise<T>

    // ── Service introspection ─────────────────────────────────────────────
    case "api_server_status": {
      const health = await requestJson<{ status?: string }>("/health")
      return (health.status ?? "running") as T
    }
    case "api_server_reload_config":
      return "ok" as T
    case "set_proxy_env":
      return "ok" as T

    // ── File sync ─────────────────────────────────────────────────────────
    // The server also auto-starts the watcher after open/create; an explicit
    // start re-runs the same rescan with the UI's source-watch config.
    case "start_project_file_watcher":
      return (
        await postJson<{ state: T }>(
          `/projects/${projectSegment(args)}/file-sync/start`,
          { sourceWatchConfig: params.sourceWatchConfig },
        )
      ).state
    case "rescan_project_files":
      return (
        await postJson<{ state: T }>(
          `/projects/${projectSegment(args)}/file-sync/rescan`,
          { sourceWatchConfig: params.sourceWatchConfig },
        )
      ).state
    case "stop_project_file_watcher":
      await postJson(`/projects/${projectSegment(args)}/file-sync/stop`, {})
      return undefined as T

    // ── Clip bridge (port 19827) ──────────────────────────────────────────
    // Read the bridge's state from the main service's /health instead of
    // fetching http://<page-host>:19827 directly. In remote/cloud deployments
    // that port is not published (and an HTTPS page cannot fetch plain HTTP),
    // so a direct probe fails even though the bridge is alive. The server
    // reports bind success and thread liveness authoritatively.
    case "clip_server_status": {
      try {
        const health = await requestJson<{ clip?: { status?: string } }>("/health")
        return (health.clip?.status ?? "error") as T
      } catch {
        return "error" as T
      }
    }

    default:
      throw new WebUiUnsupportedError(command)
  }
}

// ── Project archive (Settings → Maintenance export/import) ────────────────

/**
 * Ask the server to write the project archive into its own `export/`
 * directory and return the resulting paths. The WebUI cannot be handed a
 * server-side save dialog, so the server picks a timestamped filename and
 * the caller can reveal the location with `openProjectFolder(directory)`.
 */
export interface ProjectExportResult {
  ok: boolean
  filename: string
  path: string
  directory: string
}

export async function exportProjectArchive(
  projectId: string,
): Promise<ProjectExportResult> {
  return requestJson<ProjectExportResult>(
    `/projects/${encodeURIComponent(projectId)}/export-archive`,
    { method: "POST" },
  )
}

/**
 * Upload an exported ``.llmwiki.zip`` and extract it into
 * ``<destination>/<name>`` on the server machine. Returns the imported
 * project path so the caller can open it right away.
 */
export async function uploadProjectArchive(
  file: File,
  name: string,
  destination: string,
): Promise<string> {
  const result = await requestJson<{ ok: boolean; path: string }>(
    apiPath("/projects/import-archive", { name, destination }),
    {
      method: "POST",
      headers: { "Content-Type": "application/zip" },
      body: file,
    },
  )
  return result.path
}

// ── Event bus (SSE) ───────────────────────────────────────────────────────

export type UnlistenFn = () => void

type Handler = (event: { payload: unknown }) => void

const listeners = new Map<string, Set<Handler>>()
const attachedNames = new Set<string>()
const attachedHandlers = new Map<string, EventListener>()
let eventSource: EventSource | null = null

function dispatch(event: string, payload: unknown): void {
  const handlers = listeners.get(event)
  if (!handlers) return
  for (const handler of [...handlers]) {
    try {
      handler({ payload })
    } catch (err) {
      console.error(`[transport] listener for "${event}" threw:`, err)
    }
  }
}

function ensureEventSource(): void {
  if (eventSource || typeof EventSource === "undefined") return
  const token = apiToken()
  const url = `${apiBase()}/events${token ? `?token=${encodeURIComponent(token)}` : ""}`
  reportEventSourceConnecting()
  const source = new EventSource(url)
  eventSource = source
  source.onopen = () => {
    reportEventSourceOpened()
  }
  source.onerror = () => {
    reportEventSourceError()
    // The error may be a transient network blip or a server restart, not an
    // auth failure — the browser auto-reconnects on its own and a still-valid
    // 7-day session must survive that. Only ask the App to re-probe
     // /auth/status: when the server definitively rejects the token it clears
     // it, closes this source via resetEventSource() and shows the gate.
    console.warn("[transport] event stream disconnected; re-checking authentication")
    notifyAuthRecheck()
   }
  for (const name of attachedNames) attachEventName(name)
}

function attachEventName(name: string): void {
  if (!eventSource) return
  const previous = attachedHandlers.get(name)
  if (previous) eventSource.removeEventListener(name, previous)
  const listener: EventListener = (event) => {
    const message = event as MessageEvent<string>
    try {
      dispatch(name, JSON.parse(message.data))
    } catch {
      dispatch(name, message.data)
    }
  }
  attachedHandlers.set(name, listener)
  eventSource.addEventListener(name, listener)
}

/**
 * Close and drop the current EventSource (if any). Called when the server
 * definitively rejects the session: the source's URL still carries the old
 * token, so after a re-login a fresh source must be created (the next
 * listen() call recreates it via ensureEventSource()).
 */
export function resetEventSource(): void {
  reportEventSourceReset()
  if (eventSource) {
    eventSource.close()
    eventSource = null
  }
  attachedHandlers.clear()
}

export async function listen<T>(
  event: string,
  handler: (event: { payload: T }) => void,
): Promise<UnlistenFn> {
  const handlers = listeners.get(event) ?? new Set<Handler>()
  const wrapped = handler as unknown as Handler
  handlers.add(wrapped)
  listeners.set(event, handlers)
  if (!attachedNames.has(event)) {
    attachedNames.add(event)
    // If a source is already open attach now; otherwise `ensureEventSource()`
    // below creates one with the current token and attaches every known name.
    if (eventSource) attachEventName(event)
  }
  ensureEventSource()
  return () => {
    handlers.delete(wrapped)
    if (handlers.size > 0) return
    listeners.delete(event)
    attachedNames.delete(event)
    const attached = attachedHandlers.get(event)
    if (attached && eventSource) eventSource.removeEventListener(event, attached)
    attachedHandlers.delete(event)
  }
}

// ── Agent turn streaming ──────────────────────────────────────────────────

const AGENT_EVENT = "agent-event"

/**
 * Drive `/projects/:id/chat` with `text/event-stream` and re-dispatch the
 * frames through the same `listen("agent-event")` channel the desktop build
 * uses, so callers stay transport-agnostic.
 */
async function streamAgentTurn(projectId: string, args: Args): Promise<string> {
  const params = (args ?? {}) as Record<string, unknown>
  const response = await request(`/projects/${encodeURIComponent(projectId)}/chat`, {
    method: "POST",
    headers: { "Content-Type": "application/json", Accept: "text/event-stream" },
    body: JSON.stringify({
      request: params.request ?? {},
      llmConfig: params.llmConfig,
      // The server also accepts `Accept: text/event-stream`, but the explicit
      // flag keeps the intent unambiguous for intermediaries.
      stream: true,
    }),
  })
  if (!response.body) throw new Error("Streaming responses are not supported in this browser")

  const reader = response.body.getReader()
  const decoder = new TextDecoder()
  let buffer = ""
  let sessionId = ""
  let runId = ""

  const handleFrame = (frame: string) => {
    const lines = frame.split("\n")
    let name = "message"
    const dataLines: string[] = []
    for (const line of lines) {
      if (line.startsWith("event:")) name = line.slice(6).trim()
      else if (line.startsWith("data:")) dataLines.push(line.slice(5).trimStart())
    }
    if (dataLines.length === 0) return
    let payload: unknown
    try {
      payload = JSON.parse(dataLines.join("\n"))
    } catch {
      return
    }
    if (name === "meta") {
      const meta = payload as { sessionId?: string; runId?: string }
      sessionId = meta.sessionId ?? sessionId
      runId = meta.runId ?? runId
      return
    }
    if (name === "agent") {
      dispatch(AGENT_EVENT, { sessionId, runId, event: payload })
      return
    }
    // Terminal frames (`done` / `error` / `cancelled`) share the agent event
    // shape so the UI can close the conversation from either path.
    dispatch(AGENT_EVENT, { sessionId, runId, event: payload, terminal: name })
  }

  try {
    for (;;) {
      const { done, value } = await reader.read()
      if (done) break
      buffer += decoder.decode(value, { stream: true })
      let boundary = buffer.indexOf("\n\n")
      while (boundary >= 0) {
        const frame = buffer.slice(0, boundary)
        buffer = buffer.slice(boundary + 2)
        handleFrame(frame)
        boundary = buffer.indexOf("\n\n")
      }
    }
    if (buffer.trim()) handleFrame(buffer)
    return sessionId
  } finally {
    await reader.cancel().catch(() => {})
    reader.releaseLock()
  }
}

// ── Asset URLs ────────────────────────────────────────────────────────────

export function convertFileSrc(path: string, _protocol?: string): string {
  return apiUrl("/files/raw", { path })
}

// ── Native dialogs (degraded in the browser) ──────────────────────────────

const DIALOG_UNAVAILABLE =
  "Native file and folder pickers are not available in the browser build yet. Use the desktop app for this action."

interface WebOpenDialogOptions {
  directory?: boolean
  multiple?: boolean
  title?: string
  defaultPath?: string
  filters?: Array<{ name: string; extensions: string[] }>
  createDirectories?: boolean
}

interface WebSaveDialogOptions {
  defaultPath?: string
  filters?: Array<{ name: string; extensions: string[] }>
}

interface WebMessageOptions {
  title?: string
  kind?: "info" | "warning" | "error"
}

/**
 * Browser dialog. Folder picking is served by the headless machine itself
 * (`POST /dialog/directory` — usually the same desktop as this tab), so the
 * native OS picker opens on click. File picking has no server counterpart yet
 * and stays degraded.
 *
 * When the native picker is unavailable (cloud/headless installs without
 * tkinter) the browser-side server filesystem picker takes over, so the
 * same call still yields a folder instead of dead-ending in an alert.
 */
export async function openDialog(
  options?: WebOpenDialogOptions,
): Promise<string | string[] | null> {
  const opts = options ?? {}
  if (!opts.directory) {
    console.warn(`[transport] ${DIALOG_UNAVAILABLE}`)
    return null
  }
  try {
    const result = await postJson<{ path: string | null }>("/dialog/directory", {
      title: opts.title ?? "",
      initialDir: opts.defaultPath ?? "",
    })
    return result.path
  } catch (err) {
    console.warn("[transport] server-side folder picker failed:", err)
    // Surface a usable picker instead of the failure: the fallback dialog
    // browses the server filesystem and also allows typing a path directly.
    const fallback = await requestServerFolderPicker({
      title: opts.title,
      initialDir: opts.defaultPath ?? "",
    })
    // undefined = no fallback UI mounted — keep the legacy alert so the
    // failure stays visible rather than reading as "the button is broken"
    // (see create-project dialog).
    if (fallback !== undefined) return fallback
    if (typeof window !== "undefined") {
      window.alert(err instanceof Error ? err.message : String(err))
    }
    return null
  }
}

// ── Server filesystem listing (fallback folder picker) ────────────────────

export interface ServerDirectoryEntry {
  name: string
  path: string
}

export interface ServerDirectoryListing {
  /** The directory this listing describes. */
  path: string
  /** Directory the "up" navigation shows; `null` at the top. */
  parent: string | null
  directories: ServerDirectoryEntry[]
}

/**
 * List the subdirectories of one server path. Empty `path` → the server
 * user's home directory. Drives on Windows are reachable via the virtual
 * `/drives` path (the listing's `parent` reports it automatically).
 */
export async function listServerDirectories(
  path: string,
): Promise<ServerDirectoryListing> {
  return requestJson<ServerDirectoryListing>(
    apiPath("/dialog/directories", { path: path ?? "" }),
  )
}

export async function saveDialog(_options?: WebSaveDialogOptions): Promise<null> {
  console.warn(`[transport] ${DIALOG_UNAVAILABLE}`)
  return null
}

export async function messageDialog(message: string, _options?: WebMessageOptions): Promise<boolean> {
  if (typeof window !== "undefined") window.alert(message)
  return true
}

// ── External opener ───────────────────────────────────────────────────────

export async function openUrl(url: string, _openWith?: string): Promise<void> {
  if (typeof window === "undefined") return
  window.open(url, "_blank", "noopener,noreferrer")
}

export async function openPath(path: string, _openWith?: string): Promise<void> {
  console.warn(`[transport] cannot reveal "${path}" from a browser tab`)
}

// ── Store (server-side app-state.json) ────────────────────────────────────

export interface StoreLike {
  get<T>(key: string): Promise<T | null>
  set(key: string, value: unknown): Promise<void>
  save(): Promise<void>
  delete(key: string): Promise<boolean>
  has(key: string): Promise<boolean>
  entries<T>(): Promise<[string, T][]>
  clear(): Promise<void>
}

export class HttpStore implements StoreLike {
  private data: Record<string, unknown> = {}
  private readonly ready: Promise<void>
  private timer: ReturnType<typeof setTimeout> | null = null
  private flushing: Promise<void> | null = null
  /** Keys removed locally since the last flush; sent as `deletes`. */
  private pendingDeletes = new Set<string>()

  constructor() {
    this.ready = this.load()
  }

  private async load(): Promise<void> {
    try {
      const response = await requestJson<{ state?: Record<string, unknown> }>("/state")
      this.data = response.state ?? {}
    } catch (err) {
      console.warn("[transport] failed to load app state:", err)
    }
  }

  async get<T>(key: string): Promise<T | null> {
    await this.ready
    const value = this.data[key]
    return (value ?? null) as T | null
  }

  async set(key: string, value: unknown): Promise<void> {
    await this.ready
    this.data[key] = value
    this.scheduleSave()
  }

  async save(): Promise<void> {
    await this.ready
    await this.flush()
  }

  async delete(key: string): Promise<boolean> {
    await this.ready
    const existed = key in this.data
    delete this.data[key]
    this.pendingDeletes.add(key)
    this.scheduleSave()
    return existed
  }

  async has(key: string): Promise<boolean> {
    await this.ready
    return key in this.data
  }

  async entries<T>(): Promise<[string, T][]> {
    await this.ready
    return Object.entries(this.data) as [string, T][]
  }

  async clear(): Promise<void> {
    await this.ready
    // Union, not replace: deletes queued since the last flush (keys already
    // gone from `data`) must still reach the server.
    for (const key of Object.keys(this.data)) this.pendingDeletes.add(key)
    this.data = {}
    this.scheduleSave()
  }

  private scheduleSave(): void {
    if (this.timer) clearTimeout(this.timer)
    this.timer = setTimeout(() => {
      this.timer = null
      void this.flush()
    }, 150)
  }

  /**
   * Flushes as a shallow merge plus an explicit delete list so concurrent tabs
   * (and Rust-side writers) never clobber each other's keys. The server never
   * replaces the whole document from a client snapshot.
   */
  private async flush(): Promise<void> {
    if (this.flushing) return this.flushing
    const deletes = [...this.pendingDeletes]
    const payload = { state: this.data, deletes }
    this.flushing = request(`/state`, {
      method: "PUT",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    })
      .then(() => {
        for (const key of deletes) this.pendingDeletes.delete(key)
      })
      .catch((err) => {
        console.error("[transport] failed to persist app state:", err)
      })
      .finally(() => {
        this.flushing = null
      })
    return this.flushing
  }
}

const stores = new Map<string, HttpStore>()

export async function loadStore(name: string, _options?: unknown): Promise<StoreLike> {
  const existing = stores.get(name)
  if (existing) return existing
  const store = new HttpStore()
  stores.set(name, store)
  return store
}

// ── Autostart (unsupported in the WebUI) ──────────────────────────────────

export async function isAutostartEnabled(): Promise<boolean> {
  return false
}

export async function enableAutostart(): Promise<void> {}

export async function disableAutostart(): Promise<void> {}

// ── Window theme (CSS media query replaces the native window) ─────────────

export type Theme = "light" | "dark"

interface WindowLike {
  theme(): Promise<Theme | null>
  setTheme(theme: Theme): Promise<void>
  setBackgroundColor(color: string): Promise<void>
  onThemeChanged(handler: (event: { payload: Theme }) => void): Promise<UnlistenFn>
}

export function getCurrentWindow(): WindowLike {
  return {
    async theme() {
      if (typeof window === "undefined") return null
      return window.matchMedia("(prefers-color-scheme: dark)").matches ? "dark" : "light"
    },
    async setTheme() {
      // The DOM class on <html> already drives the whole palette.
    },
    async setBackgroundColor() {
      // No native window to paint.
    },
    async onThemeChanged(handler) {
      if (typeof window === "undefined") return () => {}
      const query = window.matchMedia("(prefers-color-scheme: dark)")
      const listener = () => handler({ payload: query.matches ? "dark" : "light" })
      query.addEventListener("change", listener)
      return () => query.removeEventListener("change", listener)
    },
  }
}
