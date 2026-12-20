import type { LlmConfig } from "@/stores/wiki-store"
import { getProviderConfig } from "@/lib/llm-providers"

/** Sample message used by the preview request. Same shape as the connection test. */
const PREVIEW_MESSAGES = [{ role: "user" as const, content: "Hello" }]

/**
 * Whether a provider speaks HTTP and can therefore be previewed with curl.
 */
export function supportsCurlPreview(config: Pick<LlmConfig, "provider">): boolean {
  return config.provider !== "claude-code" && config.provider !== "codex-cli"
}

/**
 * Wrap a value in POSIX single quotes, escaping embedded single quotes with
 * the `'\''` close-escape-reopen sequence. The result is safe to paste into a
 * POSIX shell verbatim (including JSON bodies with quotes and newlines).
 */
export function shellSingleQuote(value: string): string {
  return `'${value.replace(/'/g, `'\\''`)}'`
}

/**
 * Build a runnable curl command for the given LLM configuration.
 *
 * The URL, headers, and body are derived from `getProviderConfig` — the exact
 * same code path the real request uses, invoked with the config VERBATIM — so
 * every provider branch (openai, anthropic, google, azure, ollama, minimax,
 * custom OpenAI/Anthropic wires) stays in sync automatically and the preview
 * mirrors the request the runtime would actually send: `stream` follows the
 * saved streaming toggle (including the streaming Gemini URL), reasoning maps
 * from the saved reasoning mode, and Anthropic-wire `max_tokens` uses the
 * budget derived from the configured context size. No sampling overrides are
 * injected — per-task knobs (temperature, stop, …) are caller-specific and
 * deliberately not pretended to be provider settings.
 *
 * Only the messages are a fixed placeholder ("Hello"): a preview has no real
 * conversation to replay, and the parameter shape is what it exists to show.
 * With streaming enabled the pasted command produces an SSE event stream in
 * the terminal rather than one JSON object; callers should surface that.
 *
 * The output contains plaintext credentials; callers must warn the user.
 */
export function buildCurlCommand(cfg: LlmConfig): string {
  if (!supportsCurlPreview(cfg)) {
    throw new Error(`${cfg.provider} uses a local subprocess transport and has no HTTP request to preview.`)
  }

  const { url, headers, buildBody } = getProviderConfig(cfg)
  const body = buildBody(PREVIEW_MESSAGES)
  const bodyText = JSON.stringify(body)

  const lines = [`curl -X POST ${shellSingleQuote(url)}`]
  for (const [name, value] of Object.entries(headers)) {
    lines.push(`  -H ${shellSingleQuote(`${name}: ${value}`)}`)
  }
  lines.push(`  --data-raw ${shellSingleQuote(bodyText)}`)
  return lines.join(" \\\n")
}
