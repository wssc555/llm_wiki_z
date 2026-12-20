import { afterEach, describe, expect, it } from "vitest"
import { createIngestTraceRecorder, useTaskTraceStore } from "./task-trace-store"
import { fileSubStepId } from "@/lib/task-trace"

const writeStep = (taskId: string) =>
  useTaskTraceStore
    .getState()
    .traces[taskId]?.steps.find((step) => step.id === "write")

afterEach(() => {
  useTaskTraceStore.getState().clear()
})

describe("task-trace-store sub-step actions", () => {
  it("beginSubStep creates a trace for an untraced task and endSubStep no-ops without one", () => {
    const store = useTaskTraceStore.getState()
    store.endSubStep("late-task", "write", "migrate")
    expect(useTaskTraceStore.getState().traces["late-task"]).toBeUndefined()

    store.beginSubStep("untraced", "write", "migrate")
    const sub = writeStep("untraced")?.subSteps?.[0]
    expect(sub).toMatchObject({ id: "migrate", status: "running" })

    store.endSubStep("untraced", "write", "migrate")
    expect(writeStep("untraced")?.subSteps?.[0].status).toBe("done")
  })

  it("failSubStep keeps the error on the stored sub-step", () => {
    const store = useTaskTraceStore.getState()
    store.beginSubStep("t1", "write", fileSubStepId("wiki/a.md"), "wiki/a.md")
    store.failSubStep("t1", "write", fileSubStepId("wiki/a.md"), "disk full")
    expect(writeStep("t1")?.subSteps?.[0]).toMatchObject({
      status: "failed",
      label: "wiki/a.md",
      error: "disk full",
    })
  })
})

describe("createIngestTraceRecorder", () => {
  it("returns a no-op recorder for a null task id", () => {
    const recorder = createIngestTraceRecorder(null)
    recorder.begin("write")
    recorder.beginSub("write", "migrate")
    recorder.endSub("write", "migrate")
    recorder.failSub("write", "repair", "boom")
    expect(useTaskTraceStore.getState().traces).toEqual({})
  })

  it("writes sub-step marks into the store for a bound task", () => {
    const recorder = createIngestTraceRecorder("task-7")
    recorder.begin("write")
    recorder.beginSub("write", "migrate")
    recorder.endSub("write", "migrate")
    recorder.beginSub("write", fileSubStepId("wiki/b.md"), "wiki/b.md")
    recorder.failSub("write", fileSubStepId("wiki/b.md"), "disk full")
    const subs = writeStep("task-7")?.subSteps
    expect(subs?.map((sub) => sub.status)).toEqual(["done", "failed"])
    expect(subs?.[1].error).toBe("disk full")
  })
})
