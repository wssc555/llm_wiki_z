import { createDirectory, writeFileBase64 } from "@/commands/fs"
import { invoke } from "@/lib/transport"
import { getFileName, normalizePath } from "@/lib/path-utils"
import type { SavedImage } from "@/lib/extract-source-images"
import { parseWithMineruResult } from "@/lib/mineru"
import { rewriteMarkdownImages } from "@/lib/markdown-image-rewrite"
import type { PdfEngineConfig, PdfEngineId } from "@/stores/wiki-store"

/**
 * Unified PDF parsing dispatch.
 *
 * The settings panel picks one engine; ingest calls {@link parsePdfWithEngine}
 * and gets the same shape back regardless of which engine ran:
 *
 * - `mineru` keeps its existing front-end path (it already speaks the MinerU
 *   cloud / self-hosted HTTP protocol).
 * - every other engine runs in the Python service; the service returns
 *   Markdown plus the extracted images, and the app writes those images to
 *   `wiki/media/<slug>/<engine>/` and rewrites the Markdown to match.
 */

export interface PdfEngineAssetOptions {
  /** Absolute path of the project the source belongs to. */
  projectPath: string
  /** Slug of the source summary — the media folder is named after it. */
  sourceSummarySlug: string
  /** Project id used by the server-side route. */
  projectId?: string
}

export interface PdfEngineParseResult {
  markdown: string
  savedImages: SavedImage[]
  /** Engine confidence in 0..1 — only pdfmux reports one. */
  confidence: number | null
  engine: PdfEngineId
}

/** One image as the service returns it. */
interface PdfEngineImagePayload {
  /** The reference the engine used inside its Markdown. */
  name: string
  /** The original reference, when it differs from `name`. */
  source?: string
  mime?: string
  /** Base64 payload. */
  data: string
}

interface PdfParseResponse {
  ok?: boolean
  engine?: string
  markdown?: string
  confidence?: number | null
  images?: PdfEngineImagePayload[]
}

const IMAGE_EXT_BY_MIME: Record<string, string> = {
  "image/png": "png",
  "image/jpeg": "jpg",
  "image/gif": "gif",
  "image/webp": "webp",
  "image/bmp": "bmp",
  "image/svg+xml": "svg",
  "image/tiff": "tiff",
}

/** Make an engine-supplied file name safe for every file system. */
export function safeEngineAssetName(raw: string, fallback: string): string {
  const decoded = (() => {
    try {
      return decodeURIComponent(raw)
    } catch {
      return raw
    }
  })()
  const cleaned = decoded
    .replace(/[<>:"|?*\x00-\x1f]/g, "_")
    .replace(/[\\/]+/g, "_")
    .replace(/^\.+$/, "_")
    .replace(/[. ]+$/g, "_")
    // A leading dot would create a hidden file.
    .replace(/^\.+/, "_")
  if (!cleaned) return fallback
  if (cleaned.length <= 80) return cleaned
  const dot = cleaned.lastIndexOf(".")
  if (dot > 0 && dot < cleaned.length - 1) {
    const ext = cleaned.slice(dot).slice(0, 16)
    return `${cleaned.slice(0, Math.max(1, 80 - ext.length))}${ext}`
  }
  return cleaned.slice(0, 80)
}

function extensionForImage(image: PdfEngineImagePayload, name: string): string {
  const mime = (image.mime ?? "").trim().toLowerCase()
  if (mime && IMAGE_EXT_BY_MIME[mime]) return IMAGE_EXT_BY_MIME[mime]
  const ext = getFileName(name).split(".").pop()?.toLowerCase() ?? ""
  if (ext && /^[a-z0-9]{1,5}$/.test(ext)) return ext
  return "png"
}

async function sha256OfBase64(base64: string): Promise<string> {
  try {
    const binary = atob(base64)
    const bytes = new Uint8Array(binary.length)
    for (let i = 0; i < binary.length; i++) bytes[i] = binary.charCodeAt(i)
    const digest = await crypto.subtle.digest("SHA-256", bytes)
    return Array.from(new Uint8Array(digest))
      .map((b) => b.toString(16).padStart(2, "0"))
      .join("")
  } catch {
    return ""
  }
}

/** Engine-specific options handed to the service. */
export function engineParseOptions(
  config: PdfEngineConfig,
  engine: PdfEngineId,
): Record<string, unknown> {
  switch (engine) {
    case "docling":
      return { endpoint: config.docling.endpoint ?? "" }
    case "marker":
      return { endpoint: config.marker.endpoint ?? "" }
    case "paddleocr":
      return { language: config.paddleocr.language || "ch" }
    case "pdfmux":
      return { quality: config.pdfmux.quality || "standard" }
    default:
      return {}
  }
}

/**
 * Write the extracted images to `wiki/media/<slug>/<engine>/` and rewrite the
 * Markdown so every reference points at the copy inside the wiki.
 */
async function persistEngineImages(
  images: PdfEngineImagePayload[],
  markdown: string,
  assets: PdfEngineAssetOptions,
  engine: PdfEngineId,
): Promise<{ markdown: string; savedImages: SavedImage[] }> {
  if (images.length === 0) return { markdown, savedImages: [] }

  const pp = normalizePath(assets.projectPath)
  const mediaDir = `${pp}/wiki/media/${assets.sourceSummarySlug}/${engine}`
  const savedImages: SavedImage[] = []
  const pathMap = new Map<string, string>()
  const usedNames = new Set<string>()

  // Runtime-defensive filter: the service response is typed, but a broken or
  // hostile endpoint could still send non-string payloads.
  const validImages = images.filter(
    (image): image is PdfEngineImagePayload & { data: string } =>
      Boolean(image) && typeof image.data === "string" && image.data.length > 0,
  )
  if (validImages.length === 0) return { markdown, savedImages: [] }

  // Created once — every image below lands in this same directory.
  await createDirectory(mediaDir)

  for (const image of validImages) {
    const original = image.source || image.name || ""
    const ext = extensionForImage(image, original)
    let fileName = `img-${savedImages.length + 1}.${ext}`
    if (original) {
      const candidate = safeEngineAssetName(getFileName(original), "")
      if (candidate) {
        const candidateExt = candidate.split(".").pop()?.toLowerCase() ?? ""
        // Only trust the engine's extension when it is a real image type.
        const suffix = /^[a-z0-9]{1,5}$/.test(candidateExt) ? `.${candidateExt}` : `.${ext}`
        fileName = candidate.endsWith(suffix) ? candidate : `${candidate}${suffix}`
      }
    }
    // Two engine images can share a base name — keep them apart.
    if (usedNames.has(fileName)) {
      const dot = fileName.lastIndexOf(".")
      const stem = dot > 0 ? fileName.slice(0, dot) : fileName
      const suffix = dot > 0 ? fileName.slice(dot) : ""
      fileName = `${stem}-${savedImages.length + 1}${suffix}`
    }
    usedNames.add(fileName)

    const relPath = `media/${assets.sourceSummarySlug}/${engine}/${fileName}`
    const absPath = `${pp}/wiki/${relPath}`
    await createDirectory(mediaDir)
    await writeFileBase64(absPath, image.data)

    savedImages.push({
      index: savedImages.length + 1,
      mimeType: image.mime || `image/${ext}`,
      page: null,
      width: 0,
      height: 0,
      relPath,
      absPath,
      sha256: await sha256OfBase64(image.data),
    })

    if (original) pathMap.set(original, relPath)
    if (image.name) pathMap.set(image.name, relPath)
    const base = getFileName(original || image.name || "")
    if (base && !pathMap.has(base)) pathMap.set(base, relPath)
  }

  return {
    markdown: pathMap.size > 0 ? rewriteMarkdownImages(markdown, pathMap) : markdown,
    savedImages,
  }
}

/**
 * Parse a PDF with the configured engine.
 *
 * Throws when the engine is missing a dependency or fails — the caller
 * (ingest) falls back to the built-in pdfium extraction.
 */
export async function parsePdfWithEngine(
  config: PdfEngineConfig,
  sourcePath: string,
  assets: PdfEngineAssetOptions,
  onProgress?: (message: string) => void,
  signal?: AbortSignal,
): Promise<PdfEngineParseResult> {
  const engine = config.activeEngine

  if (engine === "mineru") {
    const result = await parseWithMineruResult(
      config.mineru,
      sourcePath,
      undefined,
      onProgress,
      signal,
      { projectPath: assets.projectPath, sourceSummarySlug: assets.sourceSummarySlug },
    )
    return {
      markdown: result.markdown,
      savedImages: result.savedImages,
      confidence: null,
      engine,
    }
  }

  const response = await invoke<PdfParseResponse>("pdf_parse", {
    projectId: assets.projectId,
    engine,
    sourcePath,
    options: engineParseOptions(config, engine),
  })

  const markdown = response?.markdown ?? ""
  const images = Array.isArray(response?.images) ? response.images : []
  const { markdown: rewritten, savedImages } = await persistEngineImages(
    images,
    markdown,
    assets,
    engine,
  )
  onProgress?.("Done")
  return {
    markdown: rewritten,
    savedImages,
    confidence: typeof response?.confidence === "number" ? response.confidence : null,
    engine,
  }
}

/** Does this engine need its model weights downloaded first? */
export function engineNeedsModels(engine: PdfEngineId): boolean {
  return engine === "docling" || engine === "marker" || engine === "paddleocr" || engine === "pdfmux"
}
