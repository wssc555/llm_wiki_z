import type { PdfEngineConfig } from "@/stores/wiki-store"

export const DEFAULT_PDF_ENGINE_CONFIG: PdfEngineConfig = {
  activeEngine: "pdfium",
  modelSource: "cn-mirror",
  mineru: {
    enabled: false, backend: "cloud", localEndpoint: "http://127.0.0.1:8000",
    localBackend: "hybrid-engine", localEffort: "medium", localParseMethod: "auto",
    localLanguage: "ch", localFormulaEnabled: true, localTableEnabled: true,
    localImageAnalysis: true, localServerUrl: "", token: "", modelVersion: "vlm",
  },
  docling: { endpoint: "" }, marker: { endpoint: "" },
  paddleocr: { language: "ch" }, pdfmux: { quality: "standard" },
}
