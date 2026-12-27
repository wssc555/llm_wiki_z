import { describe, expect, it } from "vitest"
import {
  buildFormattedResponse,
  crossesLocalYear,
  customTrendBucketMs,
  formatDurationCell,
  formatLocalDateTimeInput,
  formatTokens,
  formatTrendTick,
  localDayEndMs,
  localDayStartMs,
  parseLocalDateTimeInput,
  prettyJson,
  trendTickIndices,
  validateTrendRangeInput,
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

  it("validates custom trend ranges and picks ladder buckets", () => {
    expect(customTrendBucketMs(30 * 60_000)).toBe(60_000)
    expect(customTrendBucketMs(3 * 3_600_000)).toBe(300_000)
    expect(customTrendBucketMs(2 * 24 * 3_600_000)).toBe(3_600_000)
    expect(customTrendBucketMs(90 * 24 * 3_600_000)).toBe(86_400_000)
    expect(customTrendBucketMs(366 * 24 * 3_600_000)).toBe(86_400_000)

    expect(validateTrendRangeInput("", "")).toEqual({ ok: false, reason: "required" })
    expect(validateTrendRangeInput("2026-06-15T12:00", "")).toEqual({
      ok: false,
      reason: "required",
    })
    expect(validateTrendRangeInput("not-a-date", "2026-06-15T13:00")).toEqual({
      ok: false,
      reason: "invalidDate",
    })
    expect(validateTrendRangeInput("2026-06-15T13:00", "2026-06-15T13:00")).toEqual({
      ok: false,
      reason: "order",
    })
    expect(validateTrendRangeInput("2026-06-15T14:00", "2026-06-15T13:00")).toEqual({
      ok: false,
      reason: "order",
    })
    expect(validateTrendRangeInput("2024-01-01T00:00", "2025-01-02T00:00")).toEqual({
      ok: false,
      reason: "tooLong",
    })
    const start = new Date(2026, 5, 15, 12, 0).getTime()
    const end = new Date(2026, 5, 15, 12, 30).getTime()
    expect(validateTrendRangeInput("2026-06-15T12:00", "2026-06-15T12:30")).toEqual({
      ok: true,
      startMs: start,
      endMs: end,
      bucketMs: 60_000,
    })
  })

  it("round-trips local datetime inputs and formats trend ticks", () => {
    const ms = new Date(2026, 5, 15, 12, 5).getTime()
    const value = "2026-06-15T12:05"
    expect(formatLocalDateTimeInput(ms)).toBe(value)
    expect(parseLocalDateTimeInput(value)).toBe(ms)
    expect(parseLocalDateTimeInput("2026-06-15 12:05")).toBeNull()
    expect(parseLocalDateTimeInput("2026-13-15T12:05")).toBeNull()
    expect(parseLocalDateTimeInput("2026-02-30T12:05")).toBeNull()
    expect(parseLocalDateTimeInput("")).toBeNull()

    expect(formatTrendTick(ms, "datetime")).toBe("06-15 12:05")
    expect(formatTrendTick(ms, "date")).toBe("06-15")
    expect(formatTrendTick(ms, "datetime", true)).toBe("2026-06-15 12:05")
    expect(formatTrendTick(ms, "date", true)).toBe("2026-06-15")
    const nextYear = new Date(2027, 0, 1, 0, 0).getTime()
    expect(crossesLocalYear(ms, nextYear)).toBe(true)
    expect(crossesLocalYear(ms, new Date(2026, 11, 31, 23, 59).getTime())).toBe(false)
  })

  it("rejects DST-skipped and repeated local times", () => {
    const previous = process.env.TZ
    try {
      process.env.TZ = "America/New_York"
      // 02:30 does not exist on the spring-forward day.
      expect(parseLocalDateTimeInput("2026-03-08T02:30")).toBeNull()
      // 01:30 occurs twice on the fall-back day.
      expect(parseLocalDateTimeInput("2026-11-01T01:30")).toBeNull()
      // Neighbouring unambiguous times still parse.
      expect(parseLocalDateTimeInput("2026-03-08T01:30")).not.toBeNull()
      expect(parseLocalDateTimeInput("2026-11-01T03:30")).not.toBeNull()
    } finally {
      if (previous === undefined) delete process.env.TZ
      else process.env.TZ = previous
    }
  })

  it("thins custom tick labels while keeping first and last buckets", () => {
    expect(trendTickIndices(0)).toEqual([])
    expect(trendTickIndices(3)).toEqual([0, 1, 2])
    expect(trendTickIndices(12)).toHaveLength(12)
    expect(trendTickIndices(16)).toHaveLength(16)
    const many = trendTickIndices(100)
    expect(many[0]).toBe(0)
    expect(many[many.length - 1]).toBe(99)
    expect(many.length).toBeLessThanOrEqual(17)
    for (let index = 1; index < many.length; index++) {
      expect(many[index]).toBeGreaterThan(many[index - 1])
    }
    // Custom hour-scale ranges thin to ~11 datetime labels, first/last kept.
    const thinned = trendTickIndices(48, 11)
    expect(thinned[0]).toBe(0)
    expect(thinned[thinned.length - 1]).toBe(47)
    expect(thinned.length).toBeLessThanOrEqual(11)
    for (let index = 1; index < thinned.length; index++) {
      expect(thinned[index]).toBeGreaterThan(thinned[index - 1])
    }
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
