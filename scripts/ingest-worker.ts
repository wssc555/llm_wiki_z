import { configureWorkerClient, waitForServerHealth } from "../src/lib/ingest-worker/client"
import { IngestWorkerRuntime } from "../src/lib/ingest-worker/runtime"

configureWorkerClient({
  serverUrl: process.env.LLM_WIKI_SERVER_URL ?? "",
  token: process.env.LLM_WIKI_WORKER_TOKEN ?? "",
  instanceId: process.env.LLM_WIKI_WORKER_INSTANCE_ID ?? "",
  serverInstanceId: process.env.LLM_WIKI_SERVER_INSTANCE_ID ?? "",
  generation: Number(process.env.LLM_WIKI_WORKER_GENERATION),
})

const worker = new IngestWorkerRuntime()
process.once("SIGTERM", () => worker.stop())
process.once("SIGINT", () => worker.stop())
waitForServerHealth().then(() => worker.run()).catch((error) => {
  console.error("[ingest-worker] fatal", error)
  process.exitCode = 1
})
