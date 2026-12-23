import { invoke } from "@/lib/transport"
import type { PdfEngineId, PdfModelSource } from "@/stores/wiki-store"

/**
 * Client for the PDF engine status / model download endpoints.
 *
 * The settings page shows a badge per engine (installed? models ready?) and
 * drives the one-click model download, so it needs the availability of every
 * engine plus the live progress of the running download.
 */

export type PdfDownloadState = "pending" | "running" | "done" | "failed" | "cancelled"

export interface PdfDownloadTask {
  engine: string
  source: string
  state: PdfDownloadState
  percent: number
  message: string
  error: string
  startedAt: number
  finishedAt: number | null
}

export type PdfModelUrlLabelKey =
  | "pdfEngine.modelSourceOfficial"
  | "pdfEngine.modelSourceMirror"

export interface PdfEngineStatus {
  id: PdfEngineId
  /** Is the engine's Python package installed? */
  available: boolean
  /** Does the engine need model weights on disk? */
  requiresModels: boolean
  /** Are the model weights present? */
  modelsReady: boolean
  /** Is a download currently running? */
  downloading: boolean
  download: PdfDownloadTask | null
  error: string
  /** Where the engine's model weights come from, per download source. */
  modelUrls?: { labelKey: PdfModelUrlLabelKey; param: string; url: string }[]
}

interface StatusResponse {
  ok?: boolean
  engines?: PdfEngineStatus[]
  modelEngines?: string[]
  sources?: string[]
}

/** Availability + model readiness of every engine. */
export async function fetchPdfEngineStatus(): Promise<PdfEngineStatus[]> {
  const response = await invoke<StatusResponse>("pdf_engines_status")
  return Array.isArray(response?.engines) ? response.engines : []
}

/** Start a background model download. */
export async function startPdfModelDownload(
  engine: PdfEngineId,
  source: PdfModelSource,
): Promise<PdfDownloadTask> {
  const response = await invoke<{ task?: PdfDownloadTask }>(
    "pdf_engine_download_models",
    { engine, source },
  )
  return (
    response?.task ?? {
      engine,
      source,
      state: "pending",
      percent: 0,
      message: "",
      error: "",
      startedAt: Date.now(),
      finishedAt: null,
    }
  )
}

/** Progress of the running (or last) download for an engine. */
export async function fetchPdfModelProgress(
  engine: PdfEngineId,
): Promise<PdfDownloadTask | null> {
  const response = await invoke<{ task?: PdfDownloadTask | null }>(
    "pdf_engine_model_progress",
    { engine },
  )
  return response?.task ?? null
}

/** Ask a running download to stop. */
export async function cancelPdfModelDownload(engine: PdfEngineId): Promise<void> {
  await invoke("pdf_engine_cancel_download", { engine })
}
