// @vitest-environment happy-dom
import { act } from "react"
import { createRoot, type Root } from "react-dom/client"
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest"
import i18n from "@/i18n"
import type { SettingsDraft, DraftSetter } from "../settings-types"
import { LOCAL_EMBEDDING_MODEL_SPECS } from "@/lib/embedding-config"

const {
  fetchEmbeddingModelStatus,
  startEmbeddingModelDownload,
  cancelEmbeddingModelDownload,
} = vi.hoisted(() => ({
  fetchEmbeddingModelStatus: vi.fn(),
  startEmbeddingModelDownload: vi.fn(),
  cancelEmbeddingModelDownload: vi.fn(),
}))

vi.mock("@/lib/embedding-models", () => ({
  fetchEmbeddingModelStatus,
  startEmbeddingModelDownload,
  cancelEmbeddingModelDownload,
}))

import { EmbeddingSection } from "./embedding-section"

const draft = {
  embeddingEnabled: true,
  embeddingMode: "local",
  embeddingEndpoint: "",
  embeddingApiKey: "",
  embeddingModel: "",
  embeddingOutputDimensionality: undefined,
  embeddingLocalModel: "nomic-embed-text",
  embeddingLocalDimension: 768,
  embeddingModelSource: "cn-mirror",
  embeddingMaxChunkChars: undefined,
  embeddingOverlapChunkChars: undefined,
  embeddingConcurrency: 2,
  embeddingBatchSize: 16,
  embeddingExtraHeaders: {},
} as SettingsDraft

const setDraft: DraftSetter = () => {}

let container: HTMLDivElement
let root: Root

function modelStatuses() {
  return Object.values(LOCAL_EMBEDDING_MODEL_SPECS).map((spec) => ({
    id: spec.id,
    spec,
    installed: spec.id === "nomic-embed-text",
    modelsReady: spec.id === "nomic-embed-text",
    downloading: false,
    percent: 0,
    message: "",
    error: "",
    download: null,
  }))
}

async function mount() {
  container = document.createElement("div")
  document.body.appendChild(container)
  root = createRoot(container)
  await act(async () => {
    root.render(<EmbeddingSection draft={draft} setDraft={setDraft} />)
  })
}

beforeEach(async () => {
  Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true })
  await i18n.changeLanguage("en")
  fetchEmbeddingModelStatus.mockReset()
  fetchEmbeddingModelStatus.mockResolvedValue(modelStatuses())
})

afterEach(async () => {
  await act(async () => {
    root?.unmount()
  })
  container?.remove()
})

describe("EmbeddingSection", () => {
  it("lists local models and exposes the download action", async () => {
    await mount()

    expect(fetchEmbeddingModelStatus).toHaveBeenCalled()
    expect(container.textContent).toContain("Local models")
    expect(container.textContent).toContain("nomic-embed-text")
    expect(container.textContent).toContain("bge-m3")
    expect(container.textContent).toContain("EmbeddingGemma 2")
    expect(container.textContent).toContain("Download model")
    expect(container.textContent).toContain("Model ready")
  })

  it("wires a download button to the selected local model and source", async () => {
    await mount()

    const button = [...container.querySelectorAll("button")].find((el) =>
      el.textContent?.includes("Download model"),
    )
    await act(async () => {
      button?.click()
    })
    expect(startEmbeddingModelDownload).toHaveBeenCalledWith("nomic-embed-text", "cn-mirror")
  })
})
