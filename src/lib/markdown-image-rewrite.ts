import { getFileName, normalizePath } from "@/lib/path-utils"

/**
 * Rewriting of Markdown image targets onto files the app wrote to disk.
 *
 * Every PDF engine hands back Markdown that references its images by
 * whatever name the engine used (a ZIP entry path for MinerU, a temp path
 * for PyMuPDF, a picture name for Docling). The app writes those images to
 * `wiki/media/<slug>/<engine>/…` and then rewrites the Markdown so the
 * references point at the copies inside the wiki.
 *
 * The lookup is deliberately forgiving: a reference may match the path map
 * by full path, by decoded path, or by bare file name — engines differ in
 * how they spell the same image.
 */

/** URLs that must never be rewritten (they are not local wiki assets). */
export function isExternalOrDataUrl(url: string): boolean {
  return /^(https?:|data:|blob:|file:|tauri:|asset:)/i.test(url)
}

/** Normalise an asset path: forward slashes, no `./`, no traversal. */
export function normalizeAssetPath(path: string): string {
  return normalizePath(path)
    .replace(/^\.\/+/, "")
    .split("/")
    .filter((part) => part && part !== "." && part !== "..")
    .join("/")
}

/** Decode a percent-encoded asset path, tolerating malformed input. */
export function decodeAssetPath(path: string): string {
  try {
    return decodeURIComponent(path)
  } catch {
    return path
  }
}

/** Percent-encode a wiki-relative path so it is a valid Markdown URL. */
export function encodeMarkdownImageUrl(relPath: string): string {
  return relPath
    .split("/")
    .map((part) =>
      encodeURIComponent(part).replace(/[!'()*]/g, (char) =>
        `%${char.charCodeAt(0).toString(16).toUpperCase()}`,
      ),
    )
    .join("/")
}

/**
 * Rewrite every image reference in ``markdown`` using ``pathMap``.
 *
 * ``pathMap`` maps the reference an engine used onto the wiki-relative path
 * of the file the app wrote.
 */
export function rewriteMarkdownImages(
  markdown: string,
  pathMap: Map<string, string>,
): string {
  const lookup = (rawUrl: string): string | null => {
    if (!rawUrl || isExternalOrDataUrl(rawUrl)) return null
    const cleaned = normalizeAssetPath(rawUrl.split("#")[0])
    if (!cleaned) return null
    const decoded = decodeAssetPath(cleaned)
    return (
      pathMap.get(cleaned) ??
      pathMap.get(decoded) ??
      pathMap.get(getFileName(decoded)) ??
      null
    )
  }

  const withMarkdownImages = markdown.replace(
    /!\[([^\]]*)]\(((?:[^()]|\([^()]*\))*)\)/g,
    (full, alt: string, target: string) => {
      const trimmed = target.trim()
      const candidates: Array<{ url: string; suffix: string }> = []
      if (trimmed.startsWith("<") && trimmed.includes(">")) {
        const end = trimmed.indexOf(">")
        candidates.push({ url: trimmed.slice(1, end), suffix: trimmed.slice(end + 1) })
      } else {
        const titleMatch = trimmed.match(/^([\s\S]+?)(\s+["'][^"']*["']\s*)$/)
        if (titleMatch) candidates.push({ url: titleMatch[1].trim(), suffix: titleMatch[2] })
        candidates.push({ url: trimmed, suffix: "" })
        const tokenMatch = trimmed.match(/^(\S+)([\s\S]*)$/)
        if (tokenMatch) candidates.push({ url: tokenMatch[1], suffix: tokenMatch[2] })
      }

      for (const candidate of candidates) {
        const rel = lookup(candidate.url)
        if (!rel) continue
        const rewrittenTarget = `${encodeMarkdownImageUrl(rel)}${candidate.suffix}`
        return `![${alt}](${rewrittenTarget})`
      }
      return full
    },
  )

  return withMarkdownImages.replace(
    /<img\b[^>]*\bsrc=(["'])([^"']+)\1[^>]*>/gi,
    (full, _quote: string, src: string) => {
      const rel = lookup(src)
      if (!rel) return full
      const alt = full.match(/\balt=(["'])([^"']*)\1/i)?.[2] ?? ""
      return `![${alt}](${encodeMarkdownImageUrl(rel)})`
    },
  )
}
