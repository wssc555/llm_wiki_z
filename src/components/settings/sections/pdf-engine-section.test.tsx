// @vitest-environment happy-dom
import { act } from "react"
import { createRoot, type Root } from "react-dom/client"
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest"
import i18n from "@/i18n"
import type { SettingsDraft, DraftSetter } from "../settings-types"
import type { PdfEngineStatus } from "@/lib/pdf-engine-status"

const { fetchPdfEngineStatus, startPdfModelDownload, cancelPdfModelDownload } = vi.hoisted(
  () => ({
    fetchPdfEngineStatus: vi.fn(),
    startPdfModelDownload: vi.fn(),
    cancelPdfModelDownload: vi.fn(),
  }),
)

vi.mock("@/lib/pdf-engine-status", () => ({
  fetchPdfEngineStatus,
  startPdfModelDownload,
  cancelPdfModelDownload,
}))
vi.mock("@/lib/mineru", () => ({
  testMineruConnection: vi.fn(),
}))

import { PdfEngineSection } from "./pdf-engine-section"

const draft = {
  pdfEngine: "marker",
  pdfModelSource: "cn-mirror",
  pdfDoclingEndpoint: "",
  pdfMarkerEndpoint: "",
  pdfPaddleocrLanguage: "ch",
  pdfPdfmuxQuality: "standard",
  mineruBackend: "cloud",
  mineruToken: "",
  mineruLocalEndpoint: "",
  mineruLocalToken: "",
  mineruLocalBackend: "pipeline",
  mineruLocalEffort: "medium",
  mineruLocalParseMethod: "auto",
  mineruLocalLanguage: "ch",
  mineruLocalFormulaEnabled: false,
  mineruLocalTableEnabled: false,
  mineruLocalImageAnalysis: false,
  mineruLocalServerUrl: "",
  mineruModelVersion: "vlm",
} as SettingsDraft

const setDraft: DraftSetter = () => {}

function status(overrides: Partial<PdfEngineStatus> = {}): PdfEngineStatus {
  return {
    id: "marker",
    available: true,
    requiresModels: true,
    modelsReady: true,
    downloading: false,
    download: null,
    error: "",
    modelUrls: [
      {
        labelKey: "pdfEngine.modelSourceOfficial",
        param: "datalab-to/marker",
        url: "https://huggingface.co/datalab-to/marker",
      },
    ],
    ...overrides,
  }
}

let container: HTMLDivElement
let root: Root

async function mount() {
  container = document.createElement("div")
  document.body.appendChild(container)
  root = createRoot(container)
  await act(async () => {
    root.render(<PdfEngineSection draft={draft} setDraft={setDraft} />)
  })
}

beforeEach(async () => {
  Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true })
  await i18n.changeLanguage("en")
  fetchPdfEngineStatus.mockReset()
})

afterEach(async () => {
  await act(async () => {
    root?.unmount()
  })
  container?.remove()
})

describe("PdfEngineSection", () => {
  it("shows ready state, download action and translated model source labels", async () => {
    fetchPdfEngineStatus.mockResolvedValue([status()])
    await mount()

    expect(container.textContent).toContain("Models ready")
    expect(container.textContent).toContain("Download models")
    expect(container.textContent).toContain("Official source: datalab-to/marker")
  })

  it("shows download progress and the cancel action", async () => {
    fetchPdfEngineStatus.mockResolvedValue([
      status({
        modelsReady: false,
        downloading: true,
        download: {
          engine: "marker",
          source: "cn-mirror",
          state: "running",
          percent: 42,
          message: "Downloading checkpoint...",
          error: "",
          startedAt: 1,
          finishedAt: null,
        },
      }),
    ])
    await mount()

    expect(container.textContent).toContain("Downloading")
    expect(container.textContent).toContain("Cancel download")
    expect(container.textContent).toContain("42%")
  })

  it("shows the cancelled state after a cancelled download", async () => {
    fetchPdfEngineStatus.mockResolvedValue([
      status({
        modelsReady: false,
        downloading: false,
        download: {
          engine: "marker",
          source: "cn-mirror",
          state: "cancelled",
          percent: 0,
          message: "",
          error: "",
          startedAt: 1,
          finishedAt: 2,
        },
      }),
    ])
    await mount()

    expect(container.textContent).toContain("Download cancelled")
    expect(container.textContent).toContain("Download models")
  })

  it("wires the download button to the selected engine and source", async () => {
    fetchPdfEngineStatus.mockResolvedValue([status()])
    await mount()

    const button = [...container.querySelectorAll("button")].find((el) =>
      el.textContent?.includes("Download models"),
    )
    await act(async () => {
      button?.click()
    })
    expect(startPdfModelDownload).toHaveBeenCalledWith("marker", "cn-mirror")
  })

  it("wires the cancel button to the downloading engine", async () => {
    fetchPdfEngineStatus.mockResolvedValue([
      status({
        modelsReady: false,
        downloading: true,
        download: {
          engine: "marker",
          source: "cn-mirror",
          state: "running",
          percent: 10,
          message: "Downloading checkpoint...",
          error: "",
          startedAt: 1,
          finishedAt: null,
        },
      }),
    ])
    await mount()

    const button = [...container.querySelectorAll("button")].find((el) =>
      el.textContent?.includes("Cancel download"),
    )
    await act(async () => {
      button?.click()
    })
    expect(cancelPdfModelDownload).toHaveBeenCalledWith("marker")
  })
})
