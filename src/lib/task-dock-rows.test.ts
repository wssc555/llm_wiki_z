import { describe, expect, it, vi } from "vitest"
import {
  dockBadgeCount,
  dockTailActivity,
  ingestProgressByTitle,
  canRestartSelected,
  isRestartableRow,
  rerunState,
  rerunTitleKey,
  showsDetailButton,
  showsRowRerun,
  restartWithFeedback,
  retryCountdownSeconds,
  retryFeedbackKey,
  type DockActivityLike,
} from "./task-dock-rows"
import { LLM_BLOCKED_BANNER, isLlmBlockedError } from "./ingest-llm-banner"

describe("dockBadgeCount", () => {
  it("counts pending + processing work only", () => {
    expect(dockBadgeCount({ pending: 2, processing: 1 })).toBe(3)
    expect(dockBadgeCount({ pending: 0, processing: 4 })).toBe(4)
    expect(dockBadgeCount({ pending: 7, processing: 0 })).toBe(7)
  })

  it("is zero with no unfinished work, so the capsule shows only the expand chevron", () => {
    // Design doc §2 口径 2: failed tasks must not drive the badge — a dead
    // queue would otherwise look busy forever. They are excluded upstream
    // (the summary only carries pending/processing), so 0 is the idle state.
    expect(dockBadgeCount({ pending: 0, processing: 0 })).toBe(0)
  })
})

describe("retryCountdownSeconds", () => {
  it("returns null when the task is not waiting on a retry", () => {
    expect(retryCountdownSeconds(undefined, 1_000)).toBeNull()
  })

  it("rounds up so a 2.2s wait reads as 3s", () => {
    expect(retryCountdownSeconds(3_200, 1_000)).toBe(3)
  })

  it("clamps to zero between the deadline passing and the scheduler waking up", () => {
    expect(retryCountdownSeconds(1_000, 5_000)).toBe(0)
  })
})

// ── Dock tail vs. queue rows (design doc 需求 1 / 需求 2) ─────────────────

function activity(overrides: Partial<DockActivityLike> & { title: string }) {
  return {
    type: "ingest",
    status: "running",
    detail: "",
    ...overrides,
  } satisfies DockActivityLike
}

describe("dockTailActivity", () => {
  it("drops ingest entries in every status so a task never renders twice", () => {
    const items = [
      activity({ title: "a.pdf", status: "running" }),
      activity({ title: "b.pdf", status: "done" }),
      activity({ title: "c.pdf", status: "error" }),
    ]
    expect(dockTailActivity(items)).toEqual([])
  })

  it("keeps lint / query entries — they have no queue row to fold into", () => {
    const items = [
      activity({ title: "lint run", type: "lint", status: "done" }),
      activity({ title: "a.pdf", type: "ingest", status: "running" }),
      activity({ title: "query", type: "query", status: "running" }),
    ]
    expect(dockTailActivity(items).map((item) => item.type)).toEqual(["lint", "query"])
  })

  it("preserves the original object identity", () => {
    const lint = activity({ title: "lint run", type: "lint", status: "done" })
    expect(dockTailActivity([lint])[0]).toBe(lint)
  })
})

describe("ingestProgressByTitle", () => {
  it("maps running ingest entries by their title (= source file name)", () => {
    const progress = ingestProgressByTitle([
      activity({ title: "a.pdf", detail: "Step 1/2: Analyzing source..." }),
      activity({ title: "b.pdf", status: "done", detail: "finished" }),
    ])
    expect(progress.get("a.pdf")).toBe("Step 1/2: Analyzing source...")
    expect(progress.has("b.pdf")).toBe(false)
  })

  it("ignores non-ingest entries and the newest duplicate wins", () => {
    const progress = ingestProgressByTitle([
      activity({ title: "a.pdf", detail: "newest" }),
      activity({ title: "a.pdf", detail: "older" }),
      activity({ title: "lint", type: "lint", detail: "linting" }),
    ])
    expect(progress.get("a.pdf")).toBe("newest")
    expect(progress.has("lint")).toBe(false)
  })

  it("is empty when nothing is running", () => {
    expect(ingestProgressByTitle([]).size).toBe(0)
  })
})

// ── Unified rerun button (design doc 需求 3) ──────────────────────────────

describe("rerunState", () => {
  it("is clickable for finished and stopped rows", () => {
    expect(rerunState("done")).toBe("rerun")
    expect(rerunState("failed")).toBe("rerun")
    expect(rerunState("cancelled")).toBe("rerun")
  })

  it("is inert while the task is queued or already running", () => {
    expect(rerunState("pending")).toBe("queued")
    expect(rerunState("processing")).toBe("running")
  })
})

describe("rerunTitleKey", () => {
  it("uses distinct copy for the destructive done rerun and the plain restart", () => {
    expect(rerunTitleKey("done")).toBe("activity.rerunDoneTitle")
    expect(rerunTitleKey("failed")).toBe("activity.rerunTitle")
    expect(rerunTitleKey("cancelled")).toBe("activity.rerunTitle")
  })

  it("explains why the button is disabled", () => {
    expect(rerunTitleKey("pending")).toBe("activity.rerunQueuedTitle")
    expect(rerunTitleKey("processing")).toBe("activity.rerunRunningTitle")
  })
})

// ── Button visibility per status (design doc 需求 2 / 3 / 4) ──────────────

describe("showsDetailButton", () => {
  it("is true only for a running task", () => {
    expect(showsDetailButton("processing")).toBe(true)
    for (const status of ["pending", "done", "failed", "cancelled"] as const) {
      expect(showsDetailButton(status), status).toBe(false)
    }
  })
})

describe("showsRowRerun", () => {
  it("is true only for a finished task — no greyed-out placeholder elsewhere", () => {
    expect(showsRowRerun("done")).toBe(true)
    for (const status of ["pending", "processing", "failed", "cancelled"] as const) {
      expect(showsRowRerun(status), status).toBe(false)
    }
  })
})

describe("canRestartSelected", () => {
  const row = (status: Parameters<typeof canRestartSelected>[0][number]["status"], error: string | null = null) => ({ status, error })

  it("hides the button on an empty selection", () => {
    expect(canRestartSelected([])).toBe(false)
  })

  it("shows it when every selected task is stopped", () => {
    expect(canRestartSelected([row("failed")])).toBe(true)
    expect(canRestartSelected([row("cancelled"), row("failed")])).toBe(true)
  })

  it("counts pending rows with the LLM banner as restartable", () => {
    const banner = "LLM not configured — set an ingest model in Settings, then resume"
    expect(canRestartSelected([row("pending", banner)])).toBe(true)
    expect(canRestartSelected([row("failed"), row("pending", banner)])).toBe(true)
    // Banner text embedded in a longer message still matches.
    expect(canRestartSelected([row("pending", `prefix: ${banner} (retry)`)])).toBe(true)
    // Dedup queue banner is a different error and must not count as restartable.
    expect(canRestartSelected([row("pending", "LLM not configured — set API key in Settings")])).toBe(false)
    expect(canRestartSelected([row("pending", "LLM not configured")])).toBe(false)
  })

  it("hides it as soon as one selected task is still queued or running", () => {
    // `every`, not `some`: retryTasks() would silently skip these and the
    // user would get a partial restart with no explanation.
    expect(canRestartSelected([row("failed"), row("pending")])).toBe(false)
    expect(canRestartSelected([row("failed"), row("processing")])).toBe(false)
    expect(canRestartSelected([row("pending")])).toBe(false)
    expect(canRestartSelected([row("processing")])).toBe(false)
    // A pending row with an ordinary error is NOT restartable — retryTasks
    // skips plain pending rows, so the button must not offer a partial restart.
    expect(canRestartSelected([row("pending", "network timeout")])).toBe(false)
  })

  it("classifies a single row consistently with the batch predicate", () => {
    expect(isRestartableRow(row("failed"))).toBe(true)
    expect(isRestartableRow(row("cancelled"))).toBe(true)
    expect(isRestartableRow(row("pending", LLM_BLOCKED_BANNER))).toBe(true)
    expect(isRestartableRow(row("pending", "network timeout"))).toBe(false)
    expect(isRestartableRow(row("pending"))).toBe(false)
    expect(isRestartableRow(row("processing"))).toBe(false)
  })
})

describe("isLlmBlockedError", () => {
  it("matches only the ingest banner text", () => {
    expect(isLlmBlockedError(LLM_BLOCKED_BANNER)).toBe(true)
    expect(isLlmBlockedError("wrapped: LLM not configured — set an ingest model in Settings, then resume")).toBe(true)
    expect(isLlmBlockedError("LLM not configured — set API key in Settings")).toBe(false)
    expect(isLlmBlockedError("LLM not configured")).toBe(false)
    expect(isLlmBlockedError("set an ingest model")).toBe(false)
    expect(isLlmBlockedError(null)).toBe(false)
    expect(isLlmBlockedError(undefined)).toBe(false)
  })
})

describe("retryFeedbackKey", () => {
  it("reports zero restarts, LLM block, or requeued count", () => {
    // A zero count names the right subject: the selection, or the whole queue.
    expect(retryFeedbackKey(0, false, "selected")).toBe("activity.retryNone")
    expect(retryFeedbackKey(0, true, "selected")).toBe("activity.retryNone")
    expect(retryFeedbackKey(0, false, "all")).toBe("activity.retryNoneAll")
    expect(retryFeedbackKey(0, true, "all")).toBe("activity.retryNoneAll")
    expect(retryFeedbackKey(3, true, "all")).toBe("activity.retryBlockedByLlm")
    expect(retryFeedbackKey(3, false, "selected")).toBe("activity.retryRequeued")
  })
})

describe("restartWithFeedback", () => {
  const run = async (requeued: number, blocked: boolean, scope: "all" | "selected") => {
    const alert = vi.fn()
    const t = vi.fn((key: string, options?: Record<string, unknown>) => `${key}|${JSON.stringify(options ?? {})}`)
    const count = await restartWithFeedback({
      restart: async () => requeued,
      blockedOnLlmConfig: () => blocked,
      scope,
      alert,
      t,
    })
    return { count, alert, t }
  }

  it.each([
    [0, false, "all", "activity.retryNoneAll"],
    [0, false, "selected", "activity.retryNone"],
    [1, false, "selected", "activity.retryRequeued"],
    [2, false, "all", "activity.retryRequeued"],
    [2, true, "all", "activity.retryBlockedByLlm"],
  ] as const)("alerts %s for count=%s blocked=%s scope=%s", async (requeued, blocked, scope, key) => {
    const { count, alert, t } = await run(requeued, blocked, scope)
    expect(count).toBe(requeued)
    expect(t).toHaveBeenCalledWith(key, { count: requeued })
    expect(alert).toHaveBeenCalledTimes(1)
    expect(alert).toHaveBeenCalledWith(`${key}|{"count":${requeued}}`)
  })

  it("does not alert when the restart command itself fails", async () => {
    const alert = vi.fn()
    await expect(restartWithFeedback({
      restart: async () => { throw new Error("inbox unavailable") },
      blockedOnLlmConfig: () => false,
      scope: "all",
      alert,
      t: (key) => key,
    })).rejects.toThrow("inbox unavailable")
    expect(alert).not.toHaveBeenCalled()
  })
})
