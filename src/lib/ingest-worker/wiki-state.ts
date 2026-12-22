import { currentPipeline } from "./context"

/** Build-time adapter for the existing pipeline's imperative configuration access. */
export const useWikiStore = { getState: () => currentPipeline().state }
export { DEFAULT_PDF_ENGINE_CONFIG } from "./defaults"

export type * from "@/stores/wiki-store"
