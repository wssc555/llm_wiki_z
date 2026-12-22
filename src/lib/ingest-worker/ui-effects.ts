import { currentPipeline } from "./context"
import type { ReviewItem } from "@/stores/review-store"
export type { ReviewItem } from "@/stores/review-store"
export { normalizeReviewItems } from "./reviews"

export const useReviewStore = {
  getState: () => ({
    get items(): ReviewItem[] { return currentPipeline().reviewItems ?? [] },
    setItems(items: ReviewItem[]) { currentPipeline().reviewItems = items },
    resolveItem(id: string, action: string) {
      const item = currentPipeline().reviewItems?.find((item) => item.id === id)
      if (item) { item.resolved = true; item.resolvedAction = action }
    },
    addItems(items: Omit<ReviewItem, "id" | "resolved" | "createdAt">[]) {
      currentPipeline().reviews.push(...items)
    },
  }),
}

// Chat-driven ingest exports are excluded from the worker entry; accidental use fails visibly.
export const useChatStore = {
  getState(): never { throw new Error("Interactive chat is unavailable in the ingest worker") },
}

export async function refreshProjectFileTree(): Promise<void> {
  const context = currentPipeline()
  context.emit({ name: "ingest://queue-updated", payload: { projectId: context.state.project!.id, filesChanged: true } })
}
