import path from "node:path"

/** Exact runtime boundaries shared by the worker bundle and import-graph audit. */
export function workerAliases(root) {
  const adapters = {
    "@/lib/transport": "transport.ts",
    "@/lib/transport/runtime": "client.ts",
    "@/stores/wiki-store": "wiki-state.ts",
    "@/stores/activity-store": "activity.ts",
    "@/stores/chat-store": "ui-effects.ts",
    "@/stores/review-store": "ui-effects.ts",
    "@/stores/task-trace-store": "trace.ts",
    "@/lib/project-file-tree-refresh": "ui-effects.ts",
    "@/lib/ingest-queue": "queue-barrier.ts",
    "@/lib/http-fetch": "http-fetch.ts",
    "./http-fetch": "http-fetch.ts",
  }
  return Object.entries(adapters).map(([find, target]) => ({
    find: new RegExp(`^${find.replace(/[.*+?^${}()|[\]\\]/g, "\\$&")}$`),
    replacement: path.resolve(root, "src/lib/ingest-worker", target),
  }))
}
