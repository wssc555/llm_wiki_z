import type { CSSProperties } from "react"

import anthropicIcon from "@/assets/provider-icons/anthropic.svg"
import atlascloudIcon from "@/assets/provider-icons/atlascloud.svg"
import azureIcon from "@/assets/provider-icons/azure.svg"
import bailianIcon from "@/assets/provider-icons/bailian.svg"
import deepseekIcon from "@/assets/provider-icons/deepseek.svg"
import geminiIcon from "@/assets/provider-icons/gemini.svg"
import groqIcon from "@/assets/provider-icons/groq.svg"
import minimaxIcon from "@/assets/provider-icons/minimax.svg"
import moonshotIcon from "@/assets/provider-icons/moonshot.svg"
import nvidiaIcon from "@/assets/provider-icons/nvidia.svg"
import ollamaIcon from "@/assets/provider-icons/ollama.svg"
import openaiIcon from "@/assets/provider-icons/openai.svg"
import volcengineIcon from "@/assets/provider-icons/volcengine.svg"
import xaiIcon from "@/assets/provider-icons/xai.svg"
import xiaomiIcon from "@/assets/provider-icons/xiaomi.svg"
import zhipuIcon from "@/assets/provider-icons/zhipu.svg"

/**
 * Vendor marks for built-in LLM presets, bundled locally so the settings
 * page works offline. Glyphs come from the vendors' official brand assets
 * (via the MIT-licensed @lobehub/icons-static-svg set; Xiaomi from
 * simple-icons). All are rendered as `currentColor` masks so they stay
 * legible in both light and dark themes.
 *
 * Keyed by preset id (not `provider`) because several presets share one
 * vendor but expose different endpoints — e.g. Kimi global/CN/Coding Plan.
 */
const ICON_BY_PRESET_ID: Record<string, string> = {
  anthropic: anthropicIcon,
  "claude-code-cli": anthropicIcon,
  "codex-cli": openaiIcon,
  openai: openaiIcon,
  google: geminiIcon,
  azure: azureIcon,
  deepseek: deepseekIcon,
  atlascloud: atlascloudIcon,
  groq: groqIcon,
  xai: xaiIcon,
  "nvidia-nim": nvidiaIcon,
  kimi: moonshotIcon,
  "kimi-cn": moonshotIcon,
  "kimi-coding-plan": moonshotIcon,
  zhipu: zhipuIcon,
  "minimax-global": minimaxIcon,
  "minimax-cn": minimaxIcon,
  "bailian-coding": bailianIcon,
  "xiaomi-mimo": xiaomiIcon,
  "volcengine-ark": volcengineIcon,
  "ollama-local": ollamaIcon,
  "ollama-cloud": ollamaIcon,
}

/** Official vendor mark for a built-in preset, if one exists. */
export function providerIconForPreset(id: string): string | undefined {
  return ICON_BY_PRESET_ID[id]
}

/**
 * Render a brand SVG as a monochrome mask tinted with `currentColor`.
 * Keeps icons readable in both light and dark themes without shipping
 * separate light/dark asset pairs.
 */
export function providerIconMaskStyle(src: string): CSSProperties {
  return {
    WebkitMaskImage: `url("${src}")`,
    maskImage: `url("${src}")`,
    WebkitMaskSize: "contain",
    maskSize: "contain",
    WebkitMaskRepeat: "no-repeat",
    maskRepeat: "no-repeat",
    WebkitMaskPosition: "center",
    maskPosition: "center",
  }
}
