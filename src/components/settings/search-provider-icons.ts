import ollamaIcon from "@/assets/provider-icons/ollama.svg"
import bochaIcon from "@/assets/search-provider-icons/bocha.svg"
import braveIcon from "@/assets/search-provider-icons/brave.svg"
import firecrawlIcon from "@/assets/search-provider-icons/firecrawl.svg"
import searxngIcon from "@/assets/search-provider-icons/searxng.svg"
import serpapiIcon from "@/assets/search-provider-icons/serpapi.svg"
import tavilyIcon from "@/assets/search-provider-icons/tavily.svg"

/**
 * Vendor marks for the web-search providers shown under
 * Settings → External sources. Bundled locally so the page works offline.
 *
 * Glyphs come from the vendors' official brand assets (MIT-licensed
 * @lobehub/icons-static-svg). SerpApi's mark is extracted from the white
 * glyph on its official favicon; the gradient tile is dropped so the icon
 * inherits `currentColor` like every other entry.
 */
export const SEARCH_PROVIDER_ICONS: Record<string, string> = {
  ollama: ollamaIcon,
  tavily: tavilyIcon,
  serpapi: serpapiIcon,
  searxng: searxngIcon,
  firecrawl: firecrawlIcon,
  brave: braveIcon,
  bocha: bochaIcon,
}
