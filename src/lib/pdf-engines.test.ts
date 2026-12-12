import { describe, it, expect, beforeEach, vi } from "vitest"

// Mock the transport so the server-side engines can be exercised without a
// running service.
vi.mock("@/lib/transport", () => ({
  invoke: vi.fn(),
}))

vi.mock("@/commands/fs", () => ({
  createDirectory: vi.fn(),
  writeFileBase64: vi.fn(),
}))

vi.mock("@/lib/mineru", () => ({
  parseWithMineruResult: vi.fn(),
}))

import { invoke } from "@/lib/transport"
import { createDirectory, writeFileBase64 } from "@/commands/fs"
import { parseWithMineruResult } from "@/lib/mineru"
import { parsePdfWithEngine, engineParseOptions, safeEngineAssetName } from "./pdf-engines"
import { DEFAULT_PDF_ENGINE_CONFIG, type PdfEngineConfig, type PdfmuxQuality } from "@/stores/wiki-store"

const mockInvoke = vi.mocked(invoke)
const mockCreateDirectory = vi.mocked(createDirectory)
const mockWriteFileBase64 = vi.mocked(writeFileBase64)
const mockParseWithMineru = vi.mocked(parseWithMineruResult)

const assets = {
  projectPath: "/project",
  sourceSummarySlug: "my-doc",
  projectId: "proj-1",
}

function configFor(engine: PdfEngineConfig["activeEngine"]): PdfEngineConfig {
  return { ...DEFAULT_PDF_ENGINE_CONFIG, activeEngine: engine }
}

beforeEach(() => {
  mockInvoke.mockReset()
  mockCreateDirectory.mockReset()
  mockWriteFileBase64.mockReset()
  mockParseWithMineru.mockReset()
  mockCreateDirectory.mockResolvedValue(undefined as unknown as void)
  mockWriteFileBase64.mockResolvedValue(undefined as unknown as void)
})

describe("pdf-engines — engineParseOptions", () => {
  it("passes the Docling endpoint", () => {
    const config = { ...DEFAULT_PDF_ENGINE_CONFIG, docling: { endpoint: "http://a:1" } }
    expect(engineParseOptions(config, "docling")).toEqual({ endpoint: "http://a:1" })
  })

  it("passes the Marker endpoint", () => {
    const config = { ...DEFAULT_PDF_ENGINE_CONFIG, marker: { endpoint: "http://b:2" } }
    expect(engineParseOptions(config, "marker")).toEqual({ endpoint: "http://b:2" })
  })

  it("passes the PaddleOCR language", () => {
    const config = { ...DEFAULT_PDF_ENGINE_CONFIG, paddleocr: { language: "en" } }
    expect(engineParseOptions(config, "paddleocr")).toEqual({ language: "en" })
  })

  it("passes the pdfmux quality", () => {
    const config = { ...DEFAULT_PDF_ENGINE_CONFIG, pdfmux: { quality: "high" as PdfmuxQuality } }
    expect(engineParseOptions(config, "pdfmux")).toEqual({ quality: "high" })
  })

  it("sends nothing for the engines without options", () => {
    expect(engineParseOptions(DEFAULT_PDF_ENGINE_CONFIG, "pymupdf")).toEqual({})
  })
})

describe("pdf-engines — parsePdfWithEngine", () => {
  it("routes MinerU through the MinerU client", async () => {
    mockParseWithMineru.mockResolvedValue({
      markdown: "mineru markdown",
      savedImages: [],
    })

    const result = await parsePdfWithEngine(configFor("mineru"), "/project/doc.pdf", assets)

    expect(mockParseWithMineru).toHaveBeenCalled()
    expect(mockInvoke).not.toHaveBeenCalled()
    expect(result.markdown).toBe("mineru markdown")
    expect(result.engine).toBe("mineru")
  })

  it("routes the server engines through the pdf_parse command", async () => {
    mockInvoke.mockResolvedValue({
      ok: true,
      engine: "docling",
      markdown: "# Docling output",
      confidence: null,
      images: [],
    })

    const result = await parsePdfWithEngine(configFor("docling"), "/project/doc.pdf", assets)

    expect(mockInvoke).toHaveBeenCalledWith("pdf_parse", {
      projectId: "proj-1",
      engine: "docling",
      sourcePath: "/project/doc.pdf",
      options: { endpoint: "" },
    })
    expect(result.markdown).toBe("# Docling output")
    expect(result.engine).toBe("docling")
  })

  it("reports the confidence the engine returned", async () => {
    mockInvoke.mockResolvedValue({
      ok: true,
      engine: "pdfmux",
      markdown: "text",
      confidence: 0.87,
      images: [],
    })

    const result = await parsePdfWithEngine(configFor("pdfmux"), "/project/doc.pdf", assets)
    expect(result.confidence).toBeCloseTo(0.87)
  })

  it("writes the extracted images under the engine folder and rewrites the Markdown", async () => {
    mockInvoke.mockResolvedValue({
      ok: true,
      engine: "pymupdf",
      markdown: "![chart](doc.pdf-0-0.png)",
      confidence: null,
      images: [
        {
          name: "doc.pdf-0-0.png",
          source: "C:/tmp/doc.pdf-0-0.png",
          mime: "image/png",
          data: "AAAA",
        },
      ],
    })

    const result = await parsePdfWithEngine(configFor("pymupdf"), "/project/doc.pdf", assets)

    expect(mockCreateDirectory).toHaveBeenCalledWith("/project/wiki/media/my-doc/pymupdf")
    expect(mockWriteFileBase64).toHaveBeenCalledWith(
      "/project/wiki/media/my-doc/pymupdf/doc.pdf-0-0.png",
      "AAAA",
    )
    expect(result.savedImages).toHaveLength(1)
    expect(result.savedImages[0].relPath).toBe("media/my-doc/pymupdf/doc.pdf-0-0.png")
    expect(result.markdown).toContain("media/my-doc/pymupdf/doc.pdf-0-0.png")
    expect(result.markdown).not.toContain("C:/tmp")
  })

  it("keeps two images with the same base name apart", async () => {
    mockInvoke.mockResolvedValue({
      ok: true,
      engine: "docling",
      markdown: "![a](x.png)\n\n![b](y.png)",
      confidence: null,
      images: [
        { name: "x.png", mime: "image/png", data: "AAAA" },
        { name: "x.png", mime: "image/png", data: "BBBB" },
      ],
    })

    const result = await parsePdfWithEngine(configFor("docling"), "/project/doc.pdf", assets)
    const paths = result.savedImages.map((image) => image.relPath)
    expect(new Set(paths).size).toBe(2)
  })

  it("propagates the server error so the caller can fall back", async () => {
    mockInvoke.mockRejectedValue(new Error("Docling is not installed"))
    await expect(
      parsePdfWithEngine(configFor("docling"), "/project/doc.pdf", assets),
    ).rejects.toThrow("Docling is not installed")
  })
})

describe("pdf-engines — safeEngineAssetName", () => {
  it("strips characters that are illegal in file names", () => {
    expect(safeEngineAssetName('a<b>c:d"e|f?g*h.png', "fallback")).toBe(
      "a_b_c_d_e_f_g_h.png",
    )
  })

  it("keeps a plain name untouched", () => {
    expect(safeEngineAssetName("chart.png", "fallback")).toBe("chart.png")
  })

  it("falls back for an empty name", () => {
    expect(safeEngineAssetName("", "fallback.png")).toBe("fallback.png")
  })

  it("never returns a path traversal", () => {
    const name = safeEngineAssetName("../../etc/passwd", "fallback")
    // The result is used as a single file name, so it must not contain a
    // separator and must not be a relative-path marker.
    expect(name).not.toContain("/")
    expect(name).not.toContain("\\")
    expect(name).not.toBe(".")
    expect(name).not.toBe("..")
  })

  it("never returns a hidden file name", () => {
    expect(safeEngineAssetName(".hidden.png", "fallback").startsWith(".")).toBe(false)
  })
})
