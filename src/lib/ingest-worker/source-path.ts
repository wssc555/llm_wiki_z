/** Supported source formats matching source-lifecycle's browser entry point. */
const extensions = new Set([
  "md", "mdx", "txt", "pdf", "doc", "docx", "docm", "ppt", "pps", "pot", "pptx",
  "pptm", "ppsx", "ppsm", "xlsx", "xlsm", "xlsb", "odt", "odp", "ods", "xls", "csv",
  "json", "html", "htm", "rtf", "xml", "yaml", "yml", "epub", "mobi", "org", "png", "jpg", "jpeg",
])

export function isIngestableSourcePath(path: string): boolean {
  const parts = path.replace(/\\/g, "/").split("/")
  if (parts.includes(".cache")) return false
  const name = parts[parts.length - 1] ?? ""
  const segments = name.split(".")
  return !name.startsWith(".") && name.includes(".") && extensions.has(segments[segments.length - 1].toLowerCase())
}
