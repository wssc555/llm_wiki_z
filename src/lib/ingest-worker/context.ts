import { AsyncLocalStorage } from "node:async_hooks"
import type { WikiState } from "@/stores/wiki-store"
import type { WorkerEvent } from "./protocol"
import type { ReviewItem } from "@/stores/review-store"

export interface PipelineContext {
  state: WikiState
  leaseToken?: string
  signal?: AbortSignal
  emit: (event: WorkerEvent) => void
  activities: Array<{ id: string; status: string; [key: string]: unknown }>
  reviews: unknown[]
  reviewItems?: ReviewItem[]
}

export const pipelineContext = new AsyncLocalStorage<PipelineContext>()

export function currentPipeline(): PipelineContext {
  const context = pipelineContext.getStore()
  if (!context) throw new Error("Headless ingest operation requires a project runtime context")
  return context
}
