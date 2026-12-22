import { currentPipeline } from "./context"

/** Worker-internal cascades already run under their project lease and commit mutex. */
export async function cancelAllTasks(): Promise<void> {
  if (!currentPipeline().leaseToken) throw new Error("Worker deletion requires a project lease")
}
