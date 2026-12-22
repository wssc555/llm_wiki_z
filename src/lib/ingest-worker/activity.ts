import { randomUUID } from "node:crypto"
import { currentPipeline } from "./context"

export const useActivityStore = {
  getState() {
    const context = currentPipeline()
    return {
      items: context.activities,
      addItem(item: { status: string; [key: string]: unknown }): string {
        const id = randomUUID()
        context.activities.push({ ...item, id })
        return id
      },
      updateItem(id: string, patch: Record<string, unknown>): void {
        Object.assign(context.activities.find((item) => item.id === id) ?? {}, patch)
      },
    }
  },
}
