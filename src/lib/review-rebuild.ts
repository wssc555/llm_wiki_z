/**
 * One-click rebuild for pending review items (design doc 需求四).
 *
 * Two-stage hybrid: cheap deterministic rules prune items whose premise has
 * disappeared (page created, compared pages deleted), then an LLM audits only
 * the surviving contradiction / duplicate / confirm / suggestion items against
 * the current page contents. Already-resolved items are never touched.
 *
 * Decisions are returned as an outcome and applied by `applyReviewRebuild`;
 * this module never mutates the store, so callers control when/whether the
 * result lands (and can discard it on project switch or abort).
 */
import { listDirectory, readFile } from "@/commands/fs"
import { streamChat } from "@/lib/llm-client"
import { hasUsableLlm } from "@/lib/has-usable-llm"
import { clampUserConcurrency } from "@/lib/concurrency-limits"
import { resolveIngestReasoning } from "@/lib/reasoning-capabilities"
import { normalizePath } from "@/lib/path-utils"
import { parseFrontmatter } from "@/lib/frontmatter"
import { missingPageAlreadyExists, normalizeForExistence } from "@/lib/review-utils"
import type { LlmConfig } from "@/stores/wiki-store"
import type { ReviewItem } from "@/stores/review-store"
import type { FileNode } from "@/types/wiki"

export const DEFAULT_REBUILD_CONCURRENCY = 3
export const REBUILD_PAGE_CONTENT_LIMIT = 4_000
export const REBUILD_TOTAL_CONTENT_LIMIT = 16_000
const REBUILD_MAX_TOKENS = 1_024

// ── Wiki page enumeration / matching ─────────────────────────────────────

export interface RebuildWikiPage {
  /** Absolute path on disk. */
  path: string
  /** Path relative to the `wiki/` directory, e.g. `entities/foo.md`. */
  relativePath: string
  /** File name without `.md`. */
  basename: string
  /** Frontmatter / heading title, when present. */
  title: string | null
}

export interface RebuildPageIndex {
  pages: RebuildWikiPage[]
  existingPageNames: Set<string>
  resolve: (ref: string) => RebuildWikiPage | undefined
}

function flattenMarkdownFiles(nodes: readonly FileNode[]): FileNode[] {
  const files: FileNode[] = []
  const walk = (list: readonly FileNode[]) => {
    for (const node of list) {
      if (node.is_dir) {
        if (node.children) walk(node.children)
        continue
      }
      if (node.name.toLowerCase().endsWith(".md")) files.push(node)
    }
  }
  walk(nodes)
  return files
}

function extractPageTitle(content: string, basename: string): string {
  const frontmatterTitle = parseFrontmatter(content).frontmatter?.title
  if (typeof frontmatterTitle === "string" && frontmatterTitle.trim()) {
    return frontmatterTitle.trim()
  }
  const heading = content.match(/^#\s+(.+)$/m)?.[1]?.trim()
  if (heading) return heading
  return basename.replace(/[-_]+/g, " ")
}

function wikiRelativePath(projectPath: string, filePath: string): string {
  const pp = normalizePath(projectPath).replace(/\/+$/, "")
  const wikiRoot = `${pp}/wiki/`
  const normalized = normalizePath(filePath)
  if (normalized.startsWith(wikiRoot)) return normalized.slice(wikiRoot.length)
  return normalized.split("/wiki/").pop() ?? normalized
}

/** Read the current wiki page list (best effort; missing wiki dir → empty). */
export async function loadRebuildWikiPages(projectPath: string): Promise<RebuildWikiPage[]> {
  const pp = normalizePath(projectPath).replace(/\/+$/, "")
  let tree: FileNode[]
  try {
    tree = await listDirectory(`${pp}/wiki`)
  } catch {
    return []
  }
  const pages: RebuildWikiPage[] = []
  for (const file of flattenMarkdownFiles(tree)) {
    if (file.name.toLowerCase() === "log.md") continue
    const relativePath = wikiRelativePath(pp, file.path)
    const basename = file.name.replace(/\.md$/i, "")
    let title: string | null = null
    try {
      title = extractPageTitle(await readFile(file.path), basename)
    } catch {
      title = basename.replace(/[-_]+/g, " ") || null
    }
    pages.push({ path: file.path, relativePath, basename, title })
  }
  return pages
}

/** Build lookup structures for existence checks and page-content resolution. */
export function buildRebuildPageIndex(
  projectPath: string,
  pages: readonly RebuildWikiPage[],
): RebuildPageIndex {
  const pp = normalizePath(projectPath).replace(/\/+$/, "").toLowerCase()
  const pathMap = new Map<string, RebuildWikiPage>()
  const titleMap = new Map<string, RebuildWikiPage>()
  const existingPageNames = new Set<string>()

  const addPathKey = (key: string, page: RebuildWikiPage) => {
    const normalized = key.toLowerCase()
    if (normalized && !pathMap.has(normalized)) pathMap.set(normalized, page)
  }

  for (const page of pages) {
    const abs = normalizePath(page.path).toLowerCase()
    const rel = page.relativePath.replace(/^\/+/, "").toLowerCase()
    const relNoExt = rel.replace(/\.md$/, "")
    const base = page.basename.toLowerCase()
    addPathKey(abs, page)
    addPathKey(abs.replace(/\.md$/, ""), page)
    addPathKey(rel, page)
    addPathKey(relNoExt, page)
    addPathKey(`wiki/${rel}`, page)
    addPathKey(`wiki/${relNoExt}`, page)
    if (base) addPathKey(base, page)
    if (page.basename) existingPageNames.add(normalizeForExistence(page.basename))
    if (page.title) {
      existingPageNames.add(normalizeForExistence(page.title))
      const titleKey = normalizeForExistence(page.title)
      if (titleKey && !titleMap.has(titleKey)) titleMap.set(titleKey, page)
    }
  }

  const resolve = (ref: string): RebuildWikiPage | undefined => {
    const trimmed = ref.trim()
    if (!trimmed) return undefined
    const raw = normalizePath(trimmed).toLowerCase()
    const withoutExt = raw.replace(/\.md$/i, "")
    const candidates = new Set<string>([
      raw,
      withoutExt,
      `wiki/${raw.replace(/^\/+/, "")}`,
      `wiki/${withoutExt.replace(/^\/+/, "")}`,
    ])
    if (pp && raw.startsWith(`${pp}/`)) {
      const rest = raw.slice(pp.length + 1)
      candidates.add(rest)
      candidates.add(rest.replace(/\.md$/i, ""))
    }
    const base = raw.split("/").pop()
    if (base) candidates.add(base.replace(/\.md$/i, ""))
    for (const candidate of candidates) {
      const hit = pathMap.get(candidate)
      if (hit) return hit
    }
    return titleMap.get(normalizeForExistence(trimmed))
  }

  return { pages: [...pages], existingPageNames, resolve }
}

// ── Stage A: deterministic rules ─────────────────────────────────────────

export type StageADecision = "delete" | "keep" | "llm"

/**
 * Rule-stage verdict for one pending review item:
 *   - missing-page: page already exists → delete; otherwise keep (terminal).
 *   - duplicate: fewer than two referenced pages still exist → delete.
 *   - contradiction: none of the referenced pages still exist → delete.
 *   - confirm / suggestion: referenced pages exist and all are gone → delete.
 * Survivors go to the LLM stage.
 */
export function decideStageA(
  item: ReviewItem,
  index: Pick<RebuildPageIndex, "existingPageNames" | "resolve">,
): StageADecision {
  if (item.type === "missing-page") {
    return missingPageAlreadyExists(item.title, index.existingPageNames) ? "delete" : "keep"
  }
  const affected = item.affectedPages ?? []
  const existingCount = affected.filter((ref) => index.resolve(ref) !== undefined).length
  switch (item.type) {
    case "duplicate":
      return existingCount < 2 ? "delete" : "llm"
    case "contradiction":
      return existingCount === 0 ? "delete" : "llm"
    case "confirm":
    case "suggestion":
      return affected.length > 0 && existingCount === 0 ? "delete" : "llm"
  }
}

// ── Stage B: LLM review ──────────────────────────────────────────────────

export interface ReviewRebuildPageSnippet {
  label: string
  /** File content, or `null` when the referenced page no longer exists. */
  content: string | null
  truncated: boolean
}

export interface ReviewRebuildPromptInput {
  item: Pick<ReviewItem, "type" | "title" | "description">
  pages: readonly ReviewRebuildPageSnippet[]
  truncatedOverall?: boolean
}

/** Build the system + user prompt used for one LLM review call. */
export function buildReviewRebuildPrompt(input: ReviewRebuildPromptInput): {
  system: string
  user: string
} {
  const system = [
    "You are auditing pending review items for a personal wiki.",
    "Given one review item and the current contents of the pages it references, decide whether the issue described by the item still exists.",
    "Be conservative: set exists=false only when the provided page contents clearly show that the issue no longer applies.",
    'Respond with ONLY one JSON object and no markdown fences or commentary: {"exists": true|false, "reason": "short explanation", "updatedDescription": "..."}',
    "- exists=false means the described issue no longer exists and the review item should be removed.",
    "- exists=true means the issue still exists. If the page contents changed but the issue persists, rewrite updatedDescription to match the current state; otherwise repeat the original description unchanged.",
  ].join("\n")

  const pageBlocks = input.pages.length > 0
    ? input.pages.map((page) => {
        if (page.content === null) return `### ${page.label}\n(page not found in the current wiki)`
        return `### ${page.label}\n${page.content}${page.truncated ? "\n...[truncated]" : ""}`
      }).join("\n\n")
    : "(no affected pages were listed for this item)"

  const user = [
    "Review item:",
    `Type: ${input.item.type}`,
    `Title: ${input.item.title}`,
    `Description: ${input.item.description || "(empty)"}`,
    `Affected pages: ${input.pages.map((page) => page.label).join(", ") || "(none)"}`,
    "",
    "Current page contents:",
    pageBlocks,
    ...(input.truncatedOverall ? ["", "Note: some page contents were truncated due to length limits."] : []),
  ].join("\n")

  return { system, user }
}

export interface ReviewRebuildJudgment {
  exists: boolean
  reason: string
  updatedDescription?: string
}

/** Pull the first balanced `{...}` object out of an LLM response. */
export function extractJsonObject(raw: string): string {
  let text = raw.trim()
  text = text.replace(/^```(?:json)?\s*/i, "")
  text = text.replace(/\s*```\s*$/i, "")
  text = text.trim()

  const start = text.indexOf("{")
  if (start === -1) return ""

  let depth = 0
  let inString = false
  let escape = false
  for (let i = start; i < text.length; i++) {
    const ch = text[i]
    if (escape) {
      escape = false
      continue
    }
    if (ch === "\\" && inString) {
      escape = true
      continue
    }
    if (ch === '"') {
      inString = !inString
      continue
    }
    if (inString) continue
    if (ch === "{") depth++
    else if (ch === "}") {
      depth--
      if (depth === 0) return text.slice(start, i + 1)
    }
  }
  return ""
}

/** Parse the strict JSON judgment; returns null when the response is unusable. */
export function parseReviewRebuildJudgment(raw: string): ReviewRebuildJudgment | null {
  const jsonText = extractJsonObject(raw)
  if (!jsonText) return null
  try {
    const parsed: unknown = JSON.parse(jsonText)
    if (!parsed || typeof parsed !== "object" || Array.isArray(parsed)) return null
    const record = parsed as Record<string, unknown>
    if (typeof record.exists !== "boolean") return null
    const reason = typeof record.reason === "string" ? record.reason.trim() : ""
    const updatedDescription =
      typeof record.updatedDescription === "string" ? record.updatedDescription.trim() : ""
    return {
      exists: record.exists,
      reason,
      ...(updatedDescription ? { updatedDescription } : {}),
    }
  } catch {
    return null
  }
}

async function requestRebuildJudgment(
  llmConfig: LlmConfig,
  prompt: { system: string; user: string },
  signal?: AbortSignal,
): Promise<string> {
  let raw = ""
  let streamError: Error | null = null
  await new Promise<void>((resolve) => {
    streamChat(
      llmConfig,
      [
        { role: "system", content: prompt.system },
        { role: "user", content: prompt.user },
      ],
      {
        onToken: (token) => {
          raw += token
        },
        onDone: () => resolve(),
        onError: (error) => {
          streamError = error instanceof Error ? error : new Error(String(error))
          resolve()
        },
      },
      signal,
      { temperature: 0.1, reasoning: resolveIngestReasoning(llmConfig), max_tokens: REBUILD_MAX_TOKENS },
    ).catch((error) => {
      streamError = error instanceof Error ? error : new Error(String(error))
      resolve()
    })
  })
  if (streamError) throw streamError
  return raw
}

async function collectPageSnippets(
  item: ReviewItem,
  index: RebuildPageIndex,
  contentCache: Map<string, string | null>,
): Promise<{ pages: ReviewRebuildPageSnippet[]; truncatedOverall: boolean }> {
  const pages: ReviewRebuildPageSnippet[] = []
  let remaining = REBUILD_TOTAL_CONTENT_LIMIT
  let truncatedOverall = false
  for (const ref of item.affectedPages ?? []) {
    const page = index.resolve(ref)
    if (!page) {
      pages.push({ label: ref, content: null, truncated: false })
      continue
    }
    let content = contentCache.get(page.path)
    if (content === undefined) {
      try {
        content = await readFile(page.path)
      } catch {
        content = null
      }
      contentCache.set(page.path, content)
    }
    if (content === null) {
      pages.push({ label: page.relativePath, content: null, truncated: false })
      continue
    }
    const budget = Math.max(0, Math.min(REBUILD_PAGE_CONTENT_LIMIT, remaining))
    let truncated = false
    let snippet = content
    if (snippet.length > budget) {
      snippet = snippet.slice(0, budget)
      truncated = true
      truncatedOverall = true
    }
    remaining = Math.max(0, remaining - snippet.length)
    pages.push({ label: page.relativePath, content: snippet, truncated })
  }
  return { pages, truncatedOverall }
}

// ── Orchestration / outcome application ──────────────────────────────────

export interface ReviewRebuildFailure {
  id: string
  title: string
  type: ReviewItem["type"]
  error: string
}

export interface ReviewRebuildCounts {
  ruleDeleted: number
  llmDeleted: number
  updated: number
  /** Items that were actually reviewed (rule or LLM) and left unchanged. */
  kept: number
  /**
   * Pending items that never received any verdict because the run was
   * cancelled (or the LLM stage was skipped for them). Distinct from `kept`:
   * "kept" asserts the item was re-checked, "unprocessed" makes no claim.
   */
  unprocessed: number
}

export interface ReviewRebuildOutcome {
  deletedIds: string[]
  updates: Array<{ id: string; description: string }>
  failures: ReviewRebuildFailure[]
  counts: ReviewRebuildCounts
  /** True when LLM review was needed but the config has no usable LLM. */
  llmSkipped: boolean
  cancelled: boolean
}

export interface RunReviewRebuildOptions {
  projectPath: string
  llmConfig: LlmConfig
  items: readonly ReviewItem[]
  signal?: AbortSignal
  onProgress?: (done: number, total: number) => void
  concurrency?: number
}

/**
 * Run both stages over the unresolved items and return what should change.
 * Failures on individual LLM items keep the original item and are reported in
 * `failures`; they never abort the rest of the run.
 */
export async function runReviewRebuild(options: RunReviewRebuildOptions): Promise<ReviewRebuildOutcome> {
  const { projectPath, llmConfig, items, signal, onProgress } = options
  const pending = items.filter((item) => !item.resolved)
  const deletedIds: string[] = []
  const updates: Array<{ id: string; description: string }> = []
  const failures: ReviewRebuildFailure[] = []
  let ruleDeleted = 0
  let ruleKept = 0
  let llmDeleted = 0
  let llmKept = 0
  let llmSkipped = false

  const pages = await loadRebuildWikiPages(projectPath)
  const index = buildRebuildPageIndex(projectPath, pages)

  const llmQueue: ReviewItem[] = []
  for (const item of pending) {
    if (signal?.aborted) break
    const decision = decideStageA(item, index)
    if (decision === "delete") {
      deletedIds.push(item.id)
      ruleDeleted++
    } else if (decision === "llm") {
      llmQueue.push(item)
    } else {
      ruleKept++
    }
  }

  if (!signal?.aborted && llmQueue.length > 0) {
    if (!hasUsableLlm(llmConfig)) {
      llmSkipped = true
    } else {
      const concurrency = clampUserConcurrency(
        options.concurrency ?? DEFAULT_REBUILD_CONCURRENCY,
        DEFAULT_REBUILD_CONCURRENCY,
      )
      const total = llmQueue.length
      const contentCache = new Map<string, string | null>()
      let nextIndex = 0
      let done = 0
      onProgress?.(0, total)

      const worker = async () => {
        while (!signal?.aborted) {
          const item = llmQueue[nextIndex++]
          if (!item) return
          try {
            const snippets = await collectPageSnippets(item, index, contentCache)
            const prompt = buildReviewRebuildPrompt({ item, ...snippets })
            const raw = await requestRebuildJudgment(llmConfig, prompt, signal)
            if (signal?.aborted) return
            const judgment = parseReviewRebuildJudgment(raw)
            if (!judgment) {
              failures.push({
                id: item.id,
                title: item.title,
                type: item.type,
                error: "LLM response did not contain a valid JSON judgment",
              })
            } else if (!judgment.exists) {
              deletedIds.push(item.id)
              llmDeleted++
            } else if (
              judgment.updatedDescription &&
              judgment.updatedDescription !== item.description
            ) {
              updates.push({ id: item.id, description: judgment.updatedDescription })
            } else {
              llmKept++
            }
          } catch (error) {
            if (signal?.aborted) return
            failures.push({
              id: item.id,
              title: item.title,
              type: item.type,
              error: error instanceof Error ? error.message : String(error),
            })
          } finally {
            done++
            onProgress?.(done, total)
          }
        }
      }

      const workerCount = Math.max(1, Math.min(concurrency, total))
      await Promise.all(Array.from({ length: workerCount }, () => worker()))
    }
  }

  return {
    deletedIds,
    updates,
    failures,
    counts: {
      ruleDeleted,
      llmDeleted,
      updated: updates.length,
      kept: ruleKept + llmKept,
      unprocessed: Math.max(
        0,
        pending.length -
          ruleDeleted -
          llmDeleted -
          ruleKept -
          llmKept -
          updates.length -
          failures.length,
      ),
    },
    llmSkipped,
    cancelled: signal?.aborted === true,
  }
}

/**
 * Apply an outcome to a review-item list. Resolved items are passed through
 * untouched; deleted items are dropped; description updates only replace the
 * `description` field (id, createdAt, and resolved state stay intact).
 */
export function applyReviewRebuild(
  items: readonly ReviewItem[],
  outcome: Pick<ReviewRebuildOutcome, "deletedIds" | "updates">,
): ReviewItem[] {
  const deleted = new Set(outcome.deletedIds)
  const updates = new Map(outcome.updates.map((update) => [update.id, update.description]))
  const next: ReviewItem[] = []
  for (const item of items) {
    if (item.resolved) {
      next.push(item)
      continue
    }
    if (deleted.has(item.id)) continue
    const description = updates.get(item.id)
    if (description !== undefined && description !== item.description) {
      next.push({ ...item, description })
    } else {
      next.push(item)
    }
  }
  return next
}
