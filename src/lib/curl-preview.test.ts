import { describe, expect, it } from "vitest"
import type { LlmConfig } from "@/stores/wiki-store"
import { buildCurlCommand, shellSingleQuote, supportsCurlPreview } from "./curl-preview"

function baseConfig(overrides: Partial<LlmConfig>): LlmConfig {
  return {
    provider: "openai",
    apiKey: "sk-test-key",
    model: "gpt-4o",
    ollamaUrl: "http://localhost:11434",
    customEndpoint: "",
    maxContextSize: 8192,
    ...overrides,
  }
}

describe("shellSingleQuote", () => {
  it("wraps plain values in single quotes", () => {
    expect(shellSingleQuote("hello")).toBe("'hello'")
  })

  it("escapes embedded single quotes with the close-escape-reopen sequence", () => {
    expect(shellSingleQuote("it's")).toBe("'it'\\''s'")
    expect(shellSingleQuote("'")).toBe("''\\'''")
  })

  it("keeps JSON bodies on one line", () => {
    const body = JSON.stringify({ a: "line1\nline2", quote: '"' })
    const quoted = shellSingleQuote(body)
    expect(quoted).not.toContain("\n")
    expect(quoted.startsWith("'")).toBe(true)
    expect(quoted.endsWith("'")).toBe(true)
  })
})

describe("supportsCurlPreview", () => {
  it("is false only for local CLI subprocess providers", () => {
    expect(supportsCurlPreview({ provider: "claude-code" })).toBe(false)
    expect(supportsCurlPreview({ provider: "codex-cli" })).toBe(false)
    expect(supportsCurlPreview({ provider: "openai" })).toBe(true)
    expect(supportsCurlPreview({ provider: "custom" })).toBe(true)
  })
})

describe("buildCurlCommand", () => {
  it("builds a streaming OpenAI command matching the saved config", () => {
    const command = buildCurlCommand(baseConfig({ provider: "openai" }))
    const lines = command.split("\n")
    expect(lines[0]).toBe("curl -X POST 'https://api.openai.com/v1/chat/completions' \\")
    expect(command).toContain("  -H 'Content-Type: application/json' \\")
    expect(command).toContain("  -H 'Authorization: Bearer sk-test-key' \\")
    expect(lines[lines.length - 1].startsWith("  --data-raw '")).toBe(true)

    const body = JSON.parse(
      lines[lines.length - 1].replace(/^  --data-raw '/, "").replace(/'$/, ""),
    )
    expect(body.model).toBe("gpt-4o")
    expect(body.stream).toBe(true)
    // No sampling overrides are injected — the body mirrors what the
    // runtime sends when callers pass no per-task overrides.
    expect(body.max_tokens).toBeUndefined()
    expect(body.messages).toEqual([{ role: "user", content: "Hello" }])
  })

  it("uses non-streaming only when the saved config disables it", () => {
    const command = buildCurlCommand(baseConfig({ provider: "openai", streamingEnabled: false }))
    expect(command).toContain('"stream":false')
  })

  it("builds an Anthropic Messages command with the context-derived max_tokens budget", () => {
    const command = buildCurlCommand(baseConfig({
      provider: "anthropic",
      apiKey: "sk-ant-key",
      model: "claude-sonnet-4-5",
    }))
    expect(command).toContain("curl -X POST 'https://api.anthropic.com/v1/messages'")
    expect(command).toContain("anthropic-version: 2023-06-01")
    expect(command).toContain("x-api-key: sk-ant-key")
    // maxContextSize 8192 → responseReserve 1228 chars → floor(1228 / 3) = 409 tokens
    expect(command).toContain('"max_tokens":409')
    expect(command).toContain('"stream":true')
    expect(command).not.toContain('"thinking"')
  })

  it("reflects the saved reasoning mode in the request body", () => {
    const openaiCommand = buildCurlCommand(baseConfig({
      provider: "openai",
      model: "gpt-5",
      reasoning: { mode: "high" },
    }))
    expect(openaiCommand).toContain('"reasoning_effort":"high"')

    const anthropicCommand = buildCurlCommand(baseConfig({
      provider: "anthropic",
      apiKey: "sk-ant-key",
      reasoning: { mode: "high" },
    }))
    // mode "high" → thinking budget 8192; max_tokens is raised above the budget
    expect(anthropicCommand).toContain('"thinking":{"type":"enabled","budget_tokens":8192}')
    expect(anthropicCommand).toContain('"max_tokens":8193')
  })

  it("uses the streaming Gemini SSE endpoint when streaming is enabled", () => {
    const command = buildCurlCommand(baseConfig({
      provider: "google",
      apiKey: "gemini-key",
      model: "gemini-2.5-pro",
    }))
    expect(command).toContain(":streamGenerateContent?alt=sse'")
    expect(command).not.toContain(":generateContent'")
    expect(command).toContain("-H 'x-goog-api-key: gemini-key'")
  })

  it("uses the non-streaming Gemini generateContent endpoint when streaming is disabled", () => {
    const command = buildCurlCommand(baseConfig({
      provider: "google",
      apiKey: "gemini-key",
      model: "gemini-2.5-pro",
      streamingEnabled: false,
    }))
    expect(command).toContain(":generateContent'")
    expect(command).not.toContain(":streamGenerateContent")
  })

  it("builds an Azure deployment command with api-key auth", () => {
    const command = buildCurlCommand(baseConfig({
      provider: "azure",
      apiKey: "azure-key",
      model: "gpt-4o-deploy",
      customEndpoint: "https://my-resource.openai.azure.com",
      azureApiVersion: "2024-10-21",
    }))
    expect(command).toContain("my-resource.openai.azure.com")
    expect(command).toContain("gpt-4o-deploy")
    expect(command).toContain("api-version=2024-10-21")
    expect(command).toContain("-H 'api-key: azure-key'")
    expect(command).not.toContain("Authorization:")
  })

  it("builds an Ollama command with localhost origin and no auth header", () => {
    const command = buildCurlCommand(baseConfig({
      provider: "ollama",
      apiKey: "",
      model: "qwen3:8b",
      ollamaUrl: "http://127.0.0.1:11434",
    }))
    expect(command).toContain("curl -X POST 'http://127.0.0.1:11434/v1/chat/completions'")
    expect(command).toContain("-H 'Origin: http://localhost'")
    expect(command).not.toContain("Authorization")
  })

  it("normalizes pasted Ollama URLs with a /v1 suffix instead of doubling it", () => {
    for (const ollamaUrl of ["http://127.0.0.1:11434/v1", "http://127.0.0.1:11434/v1/chat/completions"]) {
      const command = buildCurlCommand(baseConfig({
        provider: "ollama",
        apiKey: "",
        model: "qwen3:8b",
        ollamaUrl,
      }))
      expect(command).toContain("curl -X POST 'http://127.0.0.1:11434/v1/chat/completions'")
      expect(command).not.toContain("/v1/v1")
    }
  })

  it("builds a MiniMax command with Bearer auth on the Anthropic wire", () => {
    const command = buildCurlCommand(baseConfig({
      provider: "minimax",
      apiKey: "mm-key",
      model: "MiniMax-M3",
      customEndpoint: "https://api.minimax.io/anthropic",
    }))
    expect(command).toContain("curl -X POST 'https://api.minimax.io/anthropic/v1/messages'")
    expect(command).toContain("-H 'Authorization: Bearer mm-key'")
    expect(command).not.toContain("x-api-key")
  })

  it("builds a custom OpenAI-compatible command with custom headers and extra body", () => {
    const command = buildCurlCommand(baseConfig({
      provider: "custom",
      apiKey: "local-key",
      model: "my-model",
      customEndpoint: "http://192.168.0.20:8080/v1",
      apiMode: "chat_completions",
      customHeaders: { "X-Tenant-ID": "team-a" },
      extraRequestBody: { enable_thinking: false },
    }))
    expect(command).toContain("curl -X POST 'http://192.168.0.20:8080/v1/chat/completions'")
    expect(command).toContain("-H 'X-Tenant-ID: team-a'")
    expect(command).toContain("-H 'Authorization: Bearer local-key'")
    expect(command).toContain('"enable_thinking":false')
    expect(command).toContain('"model":"my-model"')
  })

  it("builds a custom Anthropic-wire command", () => {
    const command = buildCurlCommand(baseConfig({
      provider: "custom",
      apiKey: "custom-ant-key",
      model: "claude-custom",
      customEndpoint: "https://gateway.example.com/anthropic",
      apiMode: "anthropic_messages",
    }))
    expect(command).toContain("curl -X POST 'https://gateway.example.com/anthropic/v1/messages'")
    expect(command).toContain("-H 'x-api-key: custom-ant-key'")
    expect(command).toContain('"model":"claude-custom"')
  })

  it("escapes single quotes appearing in credentials", () => {
    const command = buildCurlCommand(baseConfig({
      provider: "openai",
      apiKey: "sk-it's-key",
    }))
    expect(command).toContain("-H 'Authorization: Bearer sk-it'\\''s-key'")
  })

  it("throws for local CLI providers that have no HTTP request", () => {
    expect(() => buildCurlCommand(baseConfig({ provider: "claude-code" }))).toThrow(/subprocess/)
    expect(() => buildCurlCommand(baseConfig({ provider: "codex-cli" }))).toThrow(/subprocess/)
  })
})
