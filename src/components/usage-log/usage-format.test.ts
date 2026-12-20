import { describe, expect, it } from "vitest"
import {
  buildFormattedResponse,
  formatDurationCell,
  formatTokens,
  localDayEndMs,
  localDayStartMs,
  prettyJson,
} from "./usage-format"

describe("usage-format", () => {
  it("formats durations below and above one second", () => {
    expect(formatDurationCell(null)).toBe("-")
    expect(formatDurationCell(undefined)).toBe("-")
    expect(formatDurationCell(320)).toBe("320 ms")
    expect(formatDurationCell(1500)).toBe("1.5 s")
  })

  it("marks estimated and mixed token counts with a tilde", () => {
    expect(formatTokens(null, "api")).toBe("-")
    expect(formatTokens(1234, "api")).toBe("1,234")
    expect(formatTokens(1234, "estimated")).toBe("~1,234")
    expect(formatTokens(1234, "mixed")).toBe("~1,234")
    expect(formatTokens(1234, "none")).toBe("1,234")
  })

  it("converts local date inputs to local day bounds", () => {
    const start = localDayStartMs("2026-12-20")
    const end = localDayEndMs("2026-12-20")
    expect(start).not.toBeNull()
    expect(end).not.toBeNull()
    expect(new Date(start as number).getHours()).toBe(0)
    expect(new Date(end as number).getHours()).toBe(23)
    expect((end as number) - (start as number)).toBeLessThan(24 * 60 * 60 * 1000)
    expect(localDayStartMs("")).toBeNull()
    expect(localDayEndMs("2026-13-40")).toBeNull()
  })

  it("pretty prints JSON and falls back to raw text", () => {
    expect(prettyJson('{"a":1}')).toBe('{\n  "a": 1\n}')
    expect(prettyJson("not json")).toBe("not json")
    expect(prettyJson(null)).toBe("")
  })

  it("rebuilds formatted response from SSE frames and JSON", () => {
    const openaiSse = [
      'data: {"choices":[{"delta":{"content":"Hel"}}]}',
      'data: {"choices":[{"delta":{"content":"lo"}}]}',
      "data: [DONE]",
    ].join("\n")
    expect(buildFormattedResponse(openaiSse)).toBe("Hello")

    const anthropicSse = [
      'data: {"type":"content_block_delta","delta":{"type":"text_delta","text":"Hi"}}',
      'data: {"type":"content_block_delta","delta":{"type":"text_delta","text":"!"}}',
    ].join("\n")
    expect(buildFormattedResponse(anthropicSse)).toBe("Hi!")

    const googleSse =
      'data: {"candidates":[{"content":{"parts":[{"text":"Gemini"}]}}]}'
    expect(buildFormattedResponse(googleSse)).toBe("Gemini")

    expect(buildFormattedResponse('{"usage":{"prompt_tokens":1}}')).toBe(
      '{\n  "usage": {\n    "prompt_tokens": 1\n  }\n}',
    )
    expect(buildFormattedResponse("plain text")).toBe("plain text")
    expect(buildFormattedResponse(null)).toBe("")
  })
})
