import { apiPath, apiUrl, postJson, request, requestJson, WebUiUnsupportedError } from "./client"
import { currentPipeline } from "./context"
import { isNotFound } from "@/lib/http-errors"
export { requestJson } from "./client"

type Args = Record<string, unknown>
export type UnlistenFn = () => void

function projectSegment(args: Args): string {
  return encodeURIComponent(String(args.projectId ?? currentPipeline().state.project!.id))
}

/** Node transport for the existing command wrappers; all writes retain server validation. */
export async function invoke<T>(command: string, args: Args = {}): Promise<T> {
  const path = String(args.path ?? "")
  switch (command) {
    case "read_file":
      return await (await request(apiPath("/fs/text", {
        path, extractImages: args.extractImages === true,
        engine: args.engine ? String(args.engine) : undefined,
      }))).text() as T
    case "preprocess_file":
      return await (await request(
        apiPath("/fs/preprocess", { path }),
        {
          method: "POST",
          signal: args.signal instanceof AbortSignal ? args.signal : undefined,
        },
      )).text() as T
    case "write_file":
    case "write_file_atomic":
    case "write_file_base64":
      await request(apiPath("/fs/text", {
        path, atomic: true,
        encoding: command === "write_file_base64" ? "base64" : undefined,
      }), {
        method: "POST", headers: { "Content-Type": "text/plain; charset=utf-8" },
        body: String(command === "write_file_base64" ? args.base64 : args.contents),
      })
      return undefined as T
    case "read_file_as_base64": return requestJson<T>(apiPath("/fs/base64", { path }))
    case "list_directory": return requestJson<T>(apiPath("/fs/list", {
      path, includeHidden: args.includeHidden === true,
      maxDepth: typeof args.maxDepth === "number" ? args.maxDepth : undefined,
    }))
    case "create_directory": await postJson("/fs/dir", { path }); return undefined as T
    case "delete_file": await request(apiPath("/fs", { path }), { method: "DELETE" }); return undefined as T
    case "copy_file": return postJson<T>("/fs/copy", { source: args.source, destination: args.destination })
    case "file_exists": {
      try { await requestJson(apiPath("/fs/stat", { path })); return true as T }
      catch (error) {
        if (isNotFound(error)) return false as T
        throw error
      }
    }
    case "get_file_size":
      return (await requestJson<{ size: number }>(apiPath("/fs/stat", { path }))).size as T
    case "get_file_modified_time":
      return (await requestJson<{ modified: number }>(apiPath("/fs/stat", { path }))).modified as T
    case "get_file_md5":
      return (await requestJson<{ md5: string }>(apiPath("/fs/stat", { path, md5: true }))).md5 as T
    case "pdf_parse": return postJson<T>(`/projects/${projectSegment(args)}/pdf-parse`, {
      engine: args.engine, sourcePath: args.sourcePath, options: args.options ?? {},
    })
    case "extract_and_save_pdf_images_cmd":
    case "extract_and_save_office_images_cmd":
      return (await postJson<{ images: T }>(`/projects/${projectSegment(args)}/extract-images`, {
        sourcePath: args.sourcePath, destDir: args.destDir, relTo: args.relTo, options: args.options,
      })).images
    case "embedding_models_status": return requestJson<T>("/embedding/models/status")
    case "embedding_fetch":
      return (await postJson<{ embedding: T }>("/embedding/fetch", {
        text: args.text, cfg: args.cfg, maxRetries: args.maxRetries, role: args.role ?? "document",
      })).embedding
    case "embedding_fetch_batch":
      return (await postJson<{ embeddings: T }>("/embedding/fetch", {
        texts: args.texts, cfg: args.cfg, role: args.role ?? "document",
      })).embeddings
    case "vector_upsert_chunks":
      return (await postJson<{ written: T }>(`/projects/${projectSegment(args)}/vector/upsert-chunks`, {
        pageId: args.pageId, chunks: args.chunks,
      })).written
    case "vector_delete_page":
      await postJson(`/projects/${projectSegment(args)}/vector/delete-page`, { pageId: args.pageId })
      return undefined as T
    case "vector_count_chunks":
    case "vector_legacy_row_count": {
      const suffix = command === "vector_count_chunks" ? "count" : "legacy-count"
      return (await requestJson<{ count: T }>(`/projects/${projectSegment(args)}/vector/${suffix}`)).count
    }
    case "vector_index_stale":
      return (await requestJson<{ stale: T }>(`/projects/${projectSegment(args)}/vector/index-stale`)).stale
    case "vector_optimize_chunks":
      await postJson(`/projects/${projectSegment(args)}/vector/optimize`, {}); return undefined as T
    default: throw new WebUiUnsupportedError(command)
  }
}

/**
 * Long-poll the server for command arrival. Resolves with the server's inbox
 * notification version; a timeout simply reports the current version. Used
 * only as an idle wake hint — the regular per-project poll stays the source
 * of truth, so a lost or failed notification costs nothing.
 */
export async function waitInboxNotification(
  waitMs: number, since: number,
): Promise<{ version: number; woke: boolean }> {
  return requestJson<{ version: number; woke: boolean }>(
    apiPath("/ingest/inbox-notification", { waitMs, since }),
  )
}
export function convertFileSrc(path: string): string { return apiUrl("/fs/raw", { path }) }

export async function load(_name: string, _options?: unknown) {
  const { state } = await requestJson<{ state: Record<string, unknown> }>("/ingest/config")
  return {
    async get<T>(key: string): Promise<T | null> { return (state[key] as T) ?? null },
    async set(_key: string, _value: unknown): Promise<never> {
      throw new Error("Worker cannot mutate the global application state")
    },
    async save(): Promise<void> {},
  }
}

export async function listen<T>(_event: string, _callback: (event: { payload: T }) => void): Promise<UnlistenFn> {
  throw new Error("CLI event streams are unavailable through the ingest worker HTTP transport")
}
