import { describe, expect, it } from "vitest"
import { formatDuration } from "./task-detail-panel"

describe("formatDuration", () => {
  it("formats sub-second durations in whole milliseconds", () => {
    expect(formatDuration(0)).toBe("0 ms")
    expect(formatDuration(420)).toBe("420 ms")
    expect(formatDuration(999)).toBe("999 ms")
  })

  it("formats seconds with one decimal below 9.95 s and rounds above", () => {
    expect(formatDuration(1_000)).toBe("1.0 s")
    expect(formatDuration(5_200)).toBe("5.2 s")
    expect(formatDuration(42_000)).toBe("42 s")
  })

  it("carries rounded seconds into the next unit instead of showing 60", () => {
    expect(formatDuration(59_940)).toBe("1 m 0 s")
    expect(formatDuration(3_599_500)).toBe("1 h 0 m 0 s")
    expect(formatDuration(86_399_500)).toBe("1 d 0 h 0 m 0 s")
  })

  it("formats minutes with seconds", () => {
    expect(formatDuration(60_000)).toBe("1 m 0.0 s")
    expect(formatDuration(205_000)).toBe("3 m 25 s")
    expect(formatDuration(86_399)).toBe("1 m 26 s")
    expect(formatDuration(86_400)).toBe("1 m 26 s")
    expect(formatDuration(3_599_000)).toBe("59 m 59 s")
  })

  it("formats hours with minutes and seconds", () => {
    expect(formatDuration(3_600_000)).toBe("1 h 0 m 0.0 s")
    expect(formatDuration(7_503_000)).toBe("2 h 5 m 3.0 s")
    expect(formatDuration(3_605_000)).toBe("1 h 0 m 5.0 s")
    // Fractional precision of the trailing seconds segment survives flooring.
    expect(formatDuration(3_661_400)).toBe("1 h 1 m 1.4 s")
    expect(formatDuration(90_060_700)).toBe("1 d 1 h 1 m 0.7 s")
  })

  it("keeps zero intermediate segments (hours, minutes and seconds all shown)", () => {
    expect(formatDuration(3_600_000 + 5_000)).toBe("1 h 0 m 5.0 s")
    expect(formatDuration(86_400_000 + 3_600_000 + 5_000)).toBe("1 d 1 h 0 m 5.0 s")
  })

  it("formats days with hours, minutes and seconds", () => {
    expect(formatDuration(86_400_000)).toBe("1 d 0 h 0 m 0.0 s")
    expect(formatDuration(86_400_000 + 3 * 3_600_000 + 5 * 60_000 + 30_000)).toBe("1 d 3 h 5 m 30 s")
  })
})
