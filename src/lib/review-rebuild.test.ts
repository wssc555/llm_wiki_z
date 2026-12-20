import { beforeEach, describe, expect, it, vi } from "vitest"

const mocks = vi.hoisted(() => ({
  listDirectory: vi.fn(),
  readFile: vi.fn(),
  streamChat: vi.fn(),
}))

vi.mock("@/commands/fs", () => ({
  listDirectory: mocks.listDirectory,
  readFile: mocks.readFile,
}))

vi.mock("@/lib/llm-client", () => ({
  streamChat: mocks.streamChat,
}))

import type { LlmConfig } from "@/stores/wiki-store"
import type { ReviewItem } from "@/stores/review-store"
import {
  applyReviewRebuild,
  buildRebuildPageIndex,
  buildReviewRebuildPrompt,
  decideStageA,
  loadRebuildWikiPages,
  parseReviewRebuildJudgment,
  runReviewRebuild,
} from "./review-rebuild"

const PROJECT = "/project"
const FOO_PATH = "/project/wiki/entities/foo.md"
const BAR_PATH = "/project/wiki/concepts/bar.md"

const FOO_CONTENT = "---\ntype: entity\ntitle: \"Foo Entity\"\n---\n\n# Foo Entity\n\nFoo body content."
const BAR_CONTENT = "---\ntype: concept\ntitle: Bar Concept\n---\n\n# Bar Concept\n\nBar body content."

const llmConfig: LlmConfig = {
  provider: "ollama",
  apiKey: "",
  model: "qwen3:8b",
  ollamaUrl: "http://localhost:11434",
  customEndpoint: "",
  maxContextSize: 8192,
}

function tree() {
  return [
    {
      name: "entities",
      is_dir: true,
      path: "/project/wiki/entities",
      children: [{ name: "foo.md", is_dir: false, path: FOO_PATH }],
    },
    {
      name: "concepts",
      is_dir: true,
      path: "/project/wiki/concepts",
      children: [{ name: "bar.md", is_dir: false, path: BAR_PATH }],
    },
    { name: "log.md", is_dir: false, path: "/project/wiki/log.md" },
  ]
}

function review(overrides: Partial<ReviewItem>): ReviewItem {
  return {
    id: overrides.id ?? "review-1",
    type: overrides.type ?? "contradiction",
    title: overrides.title ?? "Item",
    description: overrides.description ?? "Original description",
    affectedPages: overrides.affectedPages,
    options: [],
    resolved: overrides.resolved ?? false,
    createdAt: overrides.createdAt ?? 1,
    ...overrides,
  }
}

beforeEach(() => {
  mocks.listDirectory.mockReset()
  mocks.readFile.mockReset()
  mocks.streamChat.mockReset()
  mocks.listDirectory.mockResolvedValue(tree())
  mocks.readFile.mockImplementation(async (path: string) => {
    if (path === FOO_PATH) return FOO_CONTENT
    if (path === BAR_PATH) return BAR_CONTENT
    throw new Error("ENOENT")
  })
})

describe("wiki page index", () => {
  it("loads markdown pages with frontmatter titles and skips log.md", async () => {
    const pages = await loadRebuildWikiPages(PROJECT)
    expect(pages.map((p) => p.relativePath)).toEqual(["entities/foo.md", "concepts/bar.md"])
    expect(pages[0].basename).toBe("foo")
    expect(pages[0].title).toBe("Foo Entity")
  })

  it("resolves affected pages by path, relative path, basename and title", async () => {
    const pages = await loadRebuildWikiPages(PROJECT)
    const index = buildRebuildPageIndex(PROJECT, pages)
    expect(index.existingPageNames.has("foo")).toBe(true)
    expect(index.existingPageNames.has("foo entity")).toBe(true)
    expect(index.existingPageNames.has("bar concept")).toBe(true)
    expect(index.resolve("entities/foo")).toBe(pages[0])
    expect(index.resolve("wiki/entities/foo.md")).toBe(pages[0])
    expect(index.resolve(`${FOO_PATH}`)).toBe(pages[0])
    expect(index.resolve("foo.md")).toBe(pages[0])
    expect(index.resolve("Foo Entity")).toBe(pages[0])
    expect(index.resolve("entities/gone")).toBeUndefined()
  })
})

describe("decideStageA", () => {
  it("deletes missing-page items whose page already exists and keeps the rest without LLM", async () => {
    const index = buildRebuildPageIndex(PROJECT, await loadRebuildWikiPages(PROJECT))
    expect(decideStageA(review({ type: "missing-page", title: "Missing page: Foo Entity" }), index)).toBe("delete")
    expect(decideStageA(review({ type: "missing-page", title: "缺失页面：Bar" }), index)).toBe("delete")
    expect(decideStageA(review({ type: "missing-page", title: "Missing page: Gamma" }), index)).toBe("keep")
  })

  it("deletes duplicate items with fewer than two surviving referenced pages", async () => {
    const index = buildRebuildPageIndex(PROJECT, await loadRebuildWikiPages(PROJECT))
    expect(decideStageA(review({
      type: "duplicate",
      affectedPages: ["entities/foo", "entities/gone"],
    }), index)).toBe("delete")
    expect(decideStageA(review({
      type: "duplicate",
      affectedPages: ["entities/foo", "concepts/bar"],
    }), index)).toBe("llm")
  })

  it("deletes contradiction and confirm/suggestion items whose pages are all gone", async () => {
    const index = buildRebuildPageIndex(PROJECT, await loadRebuildWikiPages(PROJECT))
    expect(decideStageA(review({ type: "contradiction", affectedPages: ["entities/gone"] }), index)).toBe("delete")
    expect(decideStageA(review({ type: "contradiction", affectedPages: ["entities/foo", "entities/gone"] }), index)).toBe("llm")
    expect(decideStageA(review({ type: "confirm", affectedPages: ["entities/gone"] }), index)).toBe("delete")
    expect(decideStageA(review({ type: "suggestion", affectedPages: ["entities/gone"] }), index)).toBe("delete")
    // No referenced pages means the rule cannot conclude anything — let the LLM look.
    expect(decideStageA(review({ type: "confirm", affectedPages: [] }), index)).toBe("llm")
    expect(decideStageA(review({ type: "suggestion" }), index)).toBe("llm")
  })
})

describe("buildReviewRebuildPrompt", () => {
  it("includes item fields, page contents, not-found markers and truncation notes", () => {
    const prompt = buildReviewRebuildPrompt({
      item: { type: "contradiction", title: "Conflicting numbers", description: "A says 1, B says 2." },
      pages: [
        { label: "entities/foo.md", content: FOO_CONTENT, truncated: false },
        { label: "entities/gone.md", content: null, truncated: false },
        { label: "concepts/bar.md", content: "clipped", truncated: true },
      ],
      truncatedOverall: true,
    })
    expect(prompt.system).toContain('"exists": true|false')
    expect(prompt.user).toContain("Type: contradiction")
    expect(prompt.user).toContain("Title: Conflicting numbers")
    expect(prompt.user).toContain("Description: A says 1, B says 2.")
    expect(prompt.user).toContain("### entities/foo.md")
    expect(prompt.user).toContain("Foo body content.")
    expect(prompt.user).toContain("(page not found in the current wiki)")
    expect(prompt.user).toContain("...[truncated]")
    expect(prompt.user).toContain("truncated due to length limits")
  })
})

describe("parseReviewRebuildJudgment", () => {
  it("parses bare, fenced and prose-wrapped JSON", () => {
    expect(parseReviewRebuildJudgment('{"exists":false,"reason":"merged"}')).toEqual({
      exists: false,
      reason: "merged",
    })
    expect(parseReviewRebuildJudgment('```json\n{"exists":true,"reason":"still valid","updatedDescription":"New desc"}\n```')).toEqual({
      exists: true,
      reason: "still valid",
      updatedDescription: "New desc",
    })
    expect(parseReviewRebuildJudgment('Here you go: {"exists": true, "reason": "ok"} — done.')).toEqual({
      exists: true,
      reason: "ok",
    })
  })

  it("returns null for malformed or non-conforming responses", () => {
    expect(parseReviewRebuildJudgment("no json here")).toBeNull()
    expect(parseReviewRebuildJudgment("{")).toBeNull()
    expect(parseReviewRebuildJudgment('{"reason":"missing exists"}')).toBeNull()
    expect(parseReviewRebuildJudgment('{"exists":"yes"}')).toBeNull()
  })
})

describe("runReviewRebuild", () => {
  it("applies stage A rules, sends survivors to the LLM and reports counts", async () => {
    const items: ReviewItem[] = [
      review({ id: "resolved-1", type: "contradiction", resolved: true, affectedPages: ["entities/foo", "concepts/bar"] }),
      review({ id: "missing-exists", type: "missing-page", title: "Missing page: Foo Entity" }),
      review({ id: "missing-keep", type: "missing-page", title: "Missing page: Nobody" }),
      review({
        id: "dup",
        type: "duplicate",
        title: "Duplicate item",
        description: "Old duplicate description",
        affectedPages: ["entities/foo", "concepts/bar"],
      }),
      review({
        id: "contra",
        type: "contradiction",
        title: "Contradiction item",
        affectedPages: ["entities/foo", "concepts/bar"],
      }),
      review({
        id: "sugg",
        type: "suggestion",
        title: "Suggestion item",
        affectedPages: ["entities/foo"],
      }),
    ]

    mocks.streamChat.mockImplementation(async (
      _config: LlmConfig,
      messages: Array<{ role: string; content: string }>,
      callbacks: { onToken: (t: string) => void; onDone: () => void; onError: (e: Error) => void },
    ) => {
      const user = messages[messages.length - 1].content
      if (user.includes("Title: Duplicate item")) {
        callbacks.onToken(JSON.stringify({
          exists: true,
          reason: "still duplicated",
          updatedDescription: "Updated duplicate description",
        }))
        callbacks.onDone()
      } else if (user.includes("Title: Contradiction item")) {
        callbacks.onToken(JSON.stringify({ exists: false, reason: "resolved by edits" }))
        callbacks.onDone()
      } else {
        callbacks.onError(new Error("timeout"))
      }
    })

    const progress: Array<[number, number]> = []
    const outcome = await runReviewRebuild({
      projectPath: PROJECT,
      llmConfig,
      items,
      onProgress: (done, total) => progress.push([done, total]),
    })

    // 3 LLM candidates: duplicate, contradiction, suggestion (missing-page is terminal)
    expect(mocks.streamChat).toHaveBeenCalledTimes(3)
    expect(progress).toContainEqual([0, 3])
    expect(progress[progress.length - 1]).toEqual([3, 3])

    expect(outcome.deletedIds.sort()).toEqual(["contra", "missing-exists"])
    expect(outcome.updates).toEqual([{ id: "dup", description: "Updated duplicate description" }])
    expect(outcome.failures).toEqual([
      { id: "sugg", title: "Suggestion item", type: "suggestion", error: "timeout" },
    ])
    expect(outcome.counts).toEqual({ ruleDeleted: 1, llmDeleted: 1, updated: 1, kept: 1, unprocessed: 0 })
    expect(outcome.llmSkipped).toBe(false)
    expect(outcome.cancelled).toBe(false)

    const next = applyReviewRebuild(items, outcome)
    expect(next.map((item) => item.id)).toEqual(["resolved-1", "missing-keep", "dup", "sugg"])
    expect(next[0]).toBe(items[0]) // resolved items untouched
    expect(next[2].description).toBe("Updated duplicate description")
    expect(next[2].createdAt).toBe(items[3].createdAt)
    expect(next[3].description).toBe("Original description")
  })

  it("runs only stage A when no usable LLM is configured", async () => {
    const items = [
      review({ id: "missing-exists", type: "missing-page", title: "Missing page: foo" }),
      review({ id: "contra", type: "contradiction", affectedPages: ["entities/foo", "concepts/bar"] }),
    ]
    const outcome = await runReviewRebuild({
      projectPath: PROJECT,
      llmConfig: { ...llmConfig, provider: "openai", apiKey: "" },
      items,
    })
    expect(mocks.streamChat).not.toHaveBeenCalled()
    expect(outcome.deletedIds).toEqual(["missing-exists"])
    expect(outcome.llmSkipped).toBe(true)
    expect(outcome.counts).toEqual({ ruleDeleted: 1, llmDeleted: 0, updated: 0, kept: 0, unprocessed: 1 })
  })

  it("truncates page contents sent to the LLM to the documented budgets", async () => {
    const huge = `---\ntitle: \"Foo Entity\"\n---\n` + "x".repeat(30_000)
    mocks.readFile.mockImplementation(async (path: string) => {
      if (path === FOO_PATH) return huge
      if (path === BAR_PATH) return BAR_CONTENT
      throw new Error("ENOENT")
    })
    mocks.streamChat.mockImplementation(async (
      _config: LlmConfig,
      messages: Array<{ role: string; content: string }>,
      callbacks: { onToken: (t: string) => void; onDone: () => void; onError: (e: Error) => void },
    ) => {
      const user = messages[messages.length - 1].content
      // Each referenced page contributes at most 4000 chars to the prompt.
      expect(user.length).toBeLessThan(12_000)
      callbacks.onToken('{"exists": true, "reason": "same"}')
      callbacks.onDone()
    })
    const outcome = await runReviewRebuild({
      projectPath: PROJECT,
      llmConfig,
      items: [review({ id: "c1", type: "contradiction", affectedPages: ["entities/foo", "concepts/bar"] })],
    })
    expect(outcome.failures).toEqual([])
    expect(outcome.counts.kept).toBe(1)
  })

  it("skips LLM work when the signal is already aborted", async () => {
    const controller = new AbortController()
    controller.abort()
    const outcome = await runReviewRebuild({
      projectPath: PROJECT,
      llmConfig,
      items: [review({ id: "c1", type: "contradiction", affectedPages: ["entities/foo"] })],
      signal: controller.signal,
    })
    expect(mocks.streamChat).not.toHaveBeenCalled()
    expect(outcome.cancelled).toBe(true)
    expect(outcome.counts.kept).toBe(0)
    expect(outcome.counts.unprocessed).toBe(1)
  })

  it("stops mid-run on abort and reports unprocessed items instead of counting them as kept", async () => {
    const controller = new AbortController()
    const items = [
      review({ id: "c1", type: "contradiction", title: "First item", affectedPages: ["entities/foo"] }),
      review({ id: "c2", type: "contradiction", title: "Second item", affectedPages: ["entities/foo"] }),
    ]
    mocks.streamChat.mockImplementation(async (
      _config: LlmConfig,
      messages: Array<{ role: string; content: string }>,
      callbacks: { onToken: (t: string) => void; onDone: () => void; onError: (e: Error) => void },
    ) => {
      const user = messages[messages.length - 1].content
      if (user.includes("Title: First item")) {
        // The user hits cancel while the first LLM call is in flight.
        controller.abort()
        callbacks.onError(new Error("aborted"))
      } else {
        callbacks.onToken('{"exists":false,"reason":"gone"}')
        callbacks.onDone()
      }
    })
    const outcome = await runReviewRebuild({
      projectPath: PROJECT,
      llmConfig,
      items,
      signal: controller.signal,
      concurrency: 1,
    })
    expect(outcome.cancelled).toBe(true)
    // The in-flight call finished (aborting) and the worker loop stopped
    // before picking up the second item.
    expect(mocks.streamChat).toHaveBeenCalledTimes(1)
    expect(outcome.deletedIds).toEqual([])
    expect(outcome.counts).toEqual({ ruleDeleted: 0, llmDeleted: 0, updated: 0, kept: 0, unprocessed: 2 })
  })
})
