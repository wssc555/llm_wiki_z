# LLM Wiki

<p align="center">
  <img src="logo.jpg" width="128" height="128" style="border-radius: 22%;" alt="LLM Wiki Logo">
</p>

<p align="center">
  <strong>A personal knowledge base that builds itself.</strong><br>
  LLM reads your documents, builds a structured wiki, and keeps it current.
</p>

<p align="center">
  <a href="#project-changes">Changes</a> •
  <a href="#what-is-this">What is this?</a> •
  <a href="#what-we-changed--added">Features</a> •
  <a href="#tech-stack">Tech Stack</a> •
  <a href="#installation">Installation</a> •
  <a href="#credits">Credits</a> •
  <a href="#license">License</a>
</p>

<p align="center">
  English | <a href="README_CN.md">中文</a> | <a href="README_JA.md">日本語</a> | <a href="README_KO.md">한국어</a>
</p>

## Project Changes

**2026.12.23**

- **Ingest trace cache evicts by last update** — the per-project trace snapshot cache (200 tasks) now orders entries by their last update, so a long-running task that keeps emitting steps is no longer the first one dropped when newer finished tasks fill the cache.
- **Trace replay never regresses live state** — attaching the queue view re-checks the live trace store per replayed payload, so a snapshot delivered over SSE while the replay loop is running is never overwritten by an older one.

**2026.12.22**

- **Persistent background ingest worker** — ingest execution now runs in a supervised Node.js worker owned by the Python service, so queue processing continues independently of the active browser view. Per-project commands are appended to a durable `.llm-wiki/ingest-commands.jsonl` inbox with idempotency keys, atomic acknowledgements, corruption quarantine, and restart recovery; queue snapshots, task traces, and worker status are relayed through authenticated server endpoints. Project mutation leases and file locks prevent the worker and API from writing the same project concurrently, while scheduled imports are also owned by the worker.
- **Worker build and runtime integration** — the build now produces a separate `dist-worker/` bundle and audits worker imports; `start.sh` and `start.bat` build or validate both WebUI and worker artifacts and warn when the worker is unavailable. Node.js 20+ is required at runtime for background ingest, and the browser no longer executes queued ingest tasks as a fallback.
- **Project export now writes to disk server-side** — "Settings → Maintenance → Export Project" no longer triggers a browser download. The server writes the complete project archive directly into an `export/` folder at the application root, with a timestamped name (`{project}.{YYYYMMDD-HHMMSS}.llmwiki.zip`); same-second collisions get a `-2`/`-3` suffix so prior backups are never overwritten. The UI shows the absolute path and offers a button to open the export folder (cross-platform: Windows / macOS / Linux). Archive contents and contract are unchanged (symlinks skipped, hidden processing state preserved), so the file remains directly importable via "Import Project". API change: the export endpoint is now `POST /api/v1/projects/{id}/export-archive` and returns JSON (`{ok, filename, path, directory}`) instead of a zip stream.
- **Browser-side server folder picker** — headless / cloud installs without tkinter no longer dead-end when a native folder dialog is requested: `openDialog` now falls back to a browser-side picker that navigates the server filesystem through a new `GET /api/v1/dialog/directories` endpoint (resolved path, parent for "up" navigation, sorted subdirectories; Windows drive roots reachable via a virtual `/drives` view). The picker also accepts a manually typed path; the native OS picker still wins whenever tkinter is available.
- **Project import from the welcome screen** — the welcome screen gains an "Import Project" button that takes a `.llmwiki.zip` archive exported from Settings → Maintenance, asks for a destination folder, uploads it, and opens the imported project. The shared browser file-picker helper was extracted into `src/lib/pick-local-file.ts`.
- **Batched wiki sidebar index** — the knowledge tree no longer issues one `/fs/text` request per markdown page (thousands on large projects): a new `GET /api/v1/projects/{id}/wiki/pages-index` returns every page's path plus an 8 KB head (frontmatter + first heading) in a single response, skipping `index.md`, `log.md`, hidden directories and symlinks, and normalizing paths to forward slashes.
- **Worker traffic exempt from the browser rate limit** — requests carrying the worker token bypass the 120 req/s `/api/v1` limiter, so worker filesystem scans and pipeline write bursts no longer throttle ingest runs or scheduled-import scans.
- **Ingest trace rehydration** — `GET /api/v1/projects/{id}/ingest/traces` returns the latest full trace snapshot per task (session-scoped, in memory, capped at 200 tasks per project, cleared on worker restart), so a page refresh restores step records for tasks that are already running instead of waiting for the worker's next step mark.
- **Lease contention no longer fails tasks** — a project lease held by another writer (HTTP 409) is treated as transient: the task requeues after 2.5 s without consuming its 3-retry budget (40 consecutive transient retries at most), a lease lost mid-run reports its root cause instead of an opaque abort, scheduled-import writes run under the worker's own lease, and synchronous `/file-sync/` rescans no longer fence ingest task starts.
- **Remote clip bridge through the main service** — clip bridge state is now reported by `GET /api/v1/health` (`clip.status`, `clip.port`) instead of a browser probe of port 19827, which remote / HTTPS deployments do not publish; the WebUI and the clip watcher use the same-origin `GET /api/v1/clips/pending`, `POST /api/v1/clips/project` and `POST /api/v1/clips/projects` endpoints instead of fetching port 19827 directly. The Chrome extension itself still posts to port 19827. The welcome screen also gains an "Import Config" button that reuses the Settings → Maintenance flow.
- i18n updates (en / zh / it / ru) and new HTTP contract tests for the directory-listing endpoint and the pages-index batch endpoint.

**2026.12.21**

- **Remote-access deployment** — `start.sh` now binds to `0.0.0.0:19828` by default (override with `LLM_WIKI_BIND_HOST=127.0.0.1`) so the WebUI can be reached from another machine. First-run password setup and the bootstrap payload are no longer loopback-only; the clip bridge on port 19827 follows the WebUI host, accepts password-gate session tokens, and reflects same-host CORS origins. Set `LLM_WIKI_IMPORT_ROOTS` (an `os.pathsep`-separated list of absolute directories) to restrict external folder-import endpoints when exposing the service.
- **Password login gate** — the WebUI now requires a password: set one on first launch, then log in on subsequent visits, with sessions remembered for 7 days. Passwords are stored only as scrypt hashes in a standalone `auth.json` (never plaintext), paired with stateless HMAC-signed session tokens that survive restarts. The gate covers every entry point — local UI, LAN WebUI and all `/api/v1/*` endpoints — and closes the bypass paths (web-token injection is disabled once a password is set, and "allow anonymous read" no longer bypasses it). Three failed logins from one IP lock it for 60 seconds. To reset, delete `auth.json` and restart; the clip server's own auth and MCP token auth are unchanged.
- **LLM usage log** — a new "Usage Log" view records every LLM call across the app (agent chat, direct API proxy, and embeddings) in an isolated SQLite database: timestamp, provider, model, status, wall-clock duration, time-to-first-token, and input / output token counts. Entries can be filtered by date range, source, provider, model and status, opened for request details (raw and formatted response, copyable), and the header shows rolling 60-second RPM / TPM. Token counts come from provider APIs when available, with a local estimate otherwise (marked `~`); secrets and inline data URIs are redacted, and records are kept for 30 days with automatic cleanup.
- **Local embedding models** — Settings → Vector Embedding can now run embedding models in-process: **nomic-embed-text** (default), **bge-m3**, and **EmbeddingGemma 2**, downloadable in-app from the China mirror or HuggingFace with progress and cancellation. New installs are preconfigured for local + nomic-embed-text but vector search stays **off** until enabled; cloud / OpenAI-compatible endpoints are unchanged. Query and document encoding use role-specific prefixes or prompts, MRL models support smaller output dimensions with re-normalization, and a persisted config fingerprint flags the index as stale after any mode / model / dimension / chunking change (survives restarts).
- **Vector index rebuild & clear** — enabling vector search exposes two confirmed operations: **Rebuild now** clears chunks and re-embeds every page, and **Clear all data** drops all vector chunks plus the legacy table (retrieval falls back to keyword / graph). Embedding calls are now handled server-side, so the WebUI no longer silently skips embeddings; the local model must be downloaded before use.
- i18n updates (en / zh / it / ru) and extensive new unit tests for the above.

**2026.12.20**

- **Application config export / import** — Settings → General can export app configuration to a JSON file and import it back: LLM providers & presets, task model routing, project overrides, search / embedding, parsing (multimodal / MinerU / PDF engine), network / proxy / API and general settings. Exports are whitelisted full snapshots with schema versioning; imports confirm the affected groups key by key, handle partial failures, and warn that the file contains plaintext API keys.
- **LLM request preview (curl)** — the LLM provider settings can generate a runnable curl command that mirrors the exact request the runtime would send (URL, headers, body, streaming mode, reasoning and token budget). Works for all HTTP providers (local-subprocess providers like Claude Code / Codex CLI are excluded); warns about plaintext credentials and about SSE output when streaming is on.
- **One-click review rebuild** — the review page can re-audit pending items in two stages: deterministic rules first prune items whose premise has disappeared (e.g. a missing-page item whose page now exists), then an LLM audits the surviving contradiction / duplicate / confirm / suggestion items against current page contents and updates descriptions where needed. Resolved items are left untouched; supports progress, cancellation, concurrency and per-item failure reporting.
- **Task trace sub-steps** — the write phase is broken into timed sub-steps (legacy-summary migration, per-file writes, truncated-file repair, index / overview updates, log update, source summaries, image injection, file-tree refresh), shown as a step-detail list in the task panel.
- **start.sh / stop.sh improvements** — `./start.sh --bg` runs the service in the background via nohup (logs to `wiki.log`, PID to `wiki.pid`); a new `./stop.sh` stops the service by PID, process name or port. The WebUI is now rebuilt on every start without a typecheck pass (`LLM_WIKI_SKIP_BUILD=1` reuses an existing `dist/` and `dist-worker/`); the earlier "rebuild only when sources are newer than `dist/`" policy and `LLM_WIKI_FORCE_BUILD` are gone.
- i18n updates (en / zh / it / ru) and extensive new unit tests for the above.

**2026.12.14**

- **Global task dock & per-task trace panel** — the sidebar-attached activity panel is replaced by a global task dock that stays visible across all views (minimized capsule with a pending/processing badge, rows kept in enqueue order), plus a task detail panel that traces the full ingest pipeline — read → parse → images → analyze → generate → write → review → cache → embed — with per-step wall-clock timing.
- **Source batch operations** — multi-select sources in the library for batch actions: batch ingest splits the selection automatically into plain ingest vs. overwrite (overwrite requires explicit confirmation, wipes derived data, then re-ingests); batch removal keeps files on disk via a persisted "removed sources" exclusion list (`.llm-wiki/removed-sources.json`) that hides them from the tree, the watcher, and ingest candidates, and allows later restore.
- **"Clear all data" wiki reset** — one-click full reset deletes every wiki page, media, chunk embeddings and caches, then rebuilds `wiki/index.md`, while keeping raw sources, project settings, and the append-only `wiki/log.md`.
- **Import sources from any folder** — the "Import folder" flow now reads any folder picked via the native directory dialog: new backend endpoints (`GET /api/v1/import-source/tree` for a read-only tree with file sizes, `POST /api/v1/projects/{id}/sources/import-folder` for guarded copying into `raw/sources/`) with path validation (no traversal, no project/source overlap).
- **Global concurrency settings** — Settings → General adds live parsing / ingest concurrency inputs that persist on their own and take effect without Save (defaults: parsing 2, ingest 1).
- **Auto-expand fix** — the task panel no longer force-opens on every queue tick; manual collapse is respected until genuinely new work arrives or everything drains.
- i18n updates (en / zh / it / ru) and extensive new unit tests for the above.

**2026.12.12**

- **Removed the Tauri desktop app** — desktop installers are no longer shipped. Run `start.bat` (Windows) or `start.sh` (macOS / Linux) to start the local service, then open the WebUI in your browser.
- **Multi-engine PDF parsing** — the MinerU-only setting became a unified **PDF Parsing Engine** selector: Docling, Marker, PaddleOCR (PP-StructureV3), PyMuPDF, and pdfmux join the built-in pdfium and MinerU — seven engines in total. Adds one-click model download (China mirror or official source) and per-engine ingest caching. The default stays **pdfium**.
- All other changes are bug fixes and UI improvements.

---

<p align="center">
  <img src="assets/overview.jpg" width="100%" alt="Overview">
</p>

## Features

- **Two-Step Chain-of-Thought Ingest** — LLM analyzes first, then generates wiki pages with source traceability and incremental cache
- **Multimodal Image Ingestion** — extract embedded images from PDFs, generate factual captions with a vision LLM, surface them in image-aware search results with lightbox preview and jump-to-source
- **Multi-format Document Parsing** — ingest PDF, Office documents, EPUB/MOBI, Org mode, images, media, web clips, and batches of URLs; pick one of seven PDF engines (pdfium, MinerU, Docling, Marker, PaddleOCR, PyMuPDF, pdfmux) with one-click model download
- **Flexible Model Configuration** — configure models per project, route Chat and Ingest independently, and manage custom providers, headers, and streaming output
- **Source-grounded Retrieval** — use Read Sources Only mode to answer exclusively from original imported material
- **Project Management & Migration** — export and import complete project archives across devices, and rebuild the Wiki index from existing pages
- **4-Signal Knowledge Graph** — relevance model with direct links, source overlap, Adamic-Adar, and type affinity
- **Louvain Community Detection** — automatic knowledge cluster discovery with cohesion scoring
- **Graph Insights** — surprising connections and knowledge gaps with one-click Deep Research
- **Vector Semantic Search** — optional embedding-based retrieval via LanceDB, supports any OpenAI-compatible endpoint
- **Persistent Ingest Queue** — serial processing with crash recovery, cancel, retry, and progress visualization, executed by a supervised background worker that keeps running when the browser tab is closed
- **Folder Import** — recursive folder import preserving directory structure, folder context as LLM classification hint
- **Source Folder Auto-Watch** — detects external changes in `raw/sources/` and keeps ingest/delete cleanup in sync
- **Deep Research** — LLM-optimized search topics, multi-query web search via Tavily, SerpApi, or SearXNG, auto-ingest results into wiki
- **Rust Backend Chat Agent** — tool-using chat runtime with wiki/source/graph/web retrieval, workspace file generation, shell approval, cancellation, and streaming tool events
- **Agent Skills** — scan and enable local `SKILL.md` folders, select skills with `/skill`, and let the Agent read skill instructions on demand
- **Generated Outputs Preview** — Agent-created Markdown, HTML, images, and other workspace files appear as outputs with preview and quick folder access
- **Mermaid Diagram Rendering** — render Mermaid code blocks directly in chat and preview, with compact syntax-error cards instead of raw parser output
- **Async Review System** — LLM flags items for human judgment, predefined actions, pre-generated search queries
- **Chrome Web Clipper** — one-click web page capture with auto-ingest into knowledge base
- **Local HTTP API + MCP Server + AI Agent Skill** — built-in `127.0.0.1:19828` JSON API and bundled MCP server for hybrid search, file read, graph traversal, and source rescan; ready-made [agent skill](https://github.com/nashsu/llm_wiki_skill) installs into Claude Code / Codex with one command (`npx skills add …`)

## What is this?

LLM Wiki is a local service with a browser WebUI that turns your documents into an organized, interlinked knowledge base — automatically. Instead of traditional RAG (retrieve-and-answer from scratch every time), the LLM **incrementally builds and maintains a persistent wiki** from your sources. Knowledge is compiled once and kept current, not re-derived on every query.

This project is based on [Karpathy's LLM Wiki pattern](https://gist.github.com/karpathy/442a6bf555914893e9891c11519de94f) — a methodology for building personal knowledge bases using LLMs. llm_wiki is created and maintained by [nash_su](https://x.com/nash_su), who implemented the core ideas as a full local web application with significant enhancements.

<p align="center">
  <img src="assets/llm_wiki_arch.jpg" width="100%" alt="LLM Wiki Architecture">
</p>

## Credits

The foundational methodology comes from **Andrej Karpathy**'s [llm-wiki.md](https://gist.github.com/karpathy/442a6bf555914893e9891c11519de94f), which describes the pattern of using LLMs to incrementally build and maintain a personal wiki. The original document is an abstract design pattern; this project is a concrete implementation with substantial extensions.

## What We Kept from the Original

The core architecture follows Karpathy's design faithfully:

- **Three-layer architecture**: Raw Sources (immutable) → Wiki (LLM-generated) → Schema (rules & config)
- **Three core operations**: Ingest, Query, Lint
- **index.md** as the content catalog and LLM navigation entry point
- **log.md** as the chronological operation record with parseable format
- **[[wikilink]]** syntax for cross-references
- **YAML frontmatter** on every wiki page
- **Obsidian compatibility** — the wiki directory works as an Obsidian vault
- **Human curates, LLM maintains** — the fundamental role division

<p align="center">
  <img src="assets/5-obsidian_compatibility.jpg" width="100%" alt="Obsidian Compatibility">
</p>

## What We Changed & Added

### 1. From CLI to WebUI Application

The original is an abstract pattern document designed to be copy-pasted to an LLM agent. We built it into a **full browser-based application** with:
- **Three-column layout**: Knowledge Tree / File Tree (left) + Chat (center) + Preview (right)
- **Icon sidebar** for switching between Wiki, Sources, Search, Graph, Lint, Review, Deep Research, Settings
- **Custom resizable panels** — drag-to-resize left and right panels with min/max constraints
- **Activity panel** — real-time processing status showing file-by-file ingest progress
- **All state persisted** — conversations, settings, review items, project config survive restarts
- **Scenario templates** — Research, Reading, Personal Growth, Business, General — each pre-configures purpose.md and schema.md

### 2. Purpose.md — The Wiki's Soul

The original has Schema (how the wiki works) but no formal place for **why** the wiki exists. We added `purpose.md`:
- Defines goals, key questions, research scope, evolving thesis
- LLM reads it during every ingest and query for context
- LLM can suggest updates based on usage patterns
- Different from schema — schema is structural rules, purpose is directional intent

### 3. Two-Step Chain-of-Thought Ingest

The original describes a single-step ingest where the LLM reads and writes simultaneously. We split it into **two sequential LLM calls** for significantly better quality:

```
Step 1 (Analysis): LLM reads source → structured analysis
  - Key entities, concepts, arguments
  - Connections to existing wiki content
  - Contradictions & tensions with existing knowledge
  - Recommendations for wiki structure

Step 2 (Generation): LLM takes analysis → generates wiki files
  - Source summary with frontmatter (type, title, sources[])
  - Entity pages, concept pages with cross-references
  - Updated index.md, log.md, overview.md
  - Review items for human judgment
  - Search queries for Deep Research
```

Additional ingest enhancements beyond the original:
- **SHA256 incremental cache** — source file content is hashed before ingest; unchanged files are skipped automatically, saving LLM tokens and time
- **Persistent ingest queue** — serial processing prevents concurrent LLM calls; queue persisted to disk, survives app restart; failed tasks auto-retry up to 3 times
- **Folder import** — recursive folder import preserving directory structure; folder path passed to LLM as classification context (e.g., "papers > energy" helps categorize content)
- **Source folder auto-watch** — files added, edited, or deleted in `raw/sources/` outside the app are picked up automatically and reuse the same ingest/delete lifecycle as in-app actions
- **Queue visualization** — Activity Panel shows progress bar, pending/processing/failed tasks with cancel and retry buttons
- **Auto-embedding** — when vector search is enabled, new pages are automatically embedded after ingest
- **Source traceability** — every generated wiki page includes a `sources: []` field in YAML frontmatter, linking back to the raw source files that contributed to it
- **overview.md auto-update** — global summary page regenerated on every ingest to reflect the latest state of the wiki
- **Guaranteed source summary** — fallback ensures a source summary page is always created, even if the LLM omits it
- **Language-aware generation** — LLM responds in the user's configured language (English or Chinese)
- **Progressive Sources view** — large source folders render progressively while scrolling, keeping big source collections responsive

### 4. Knowledge Graph with Relevance Model

<p align="center">
  <img src="assets/3-knowledge_graph.jpg" width="100%" alt="Knowledge Graph">
</p>

The original mentions `[[wikilinks]]` for cross-references but has no graph analysis. We built a **full knowledge graph visualization and relevance engine**:

**4-Signal Relevance Model:**
| Signal | Weight | Description |
|--------|--------|-------------|
| Direct link | ×3.0 | Pages linked via `[[wikilinks]]` |
| Source overlap | ×4.0 | Pages sharing the same raw source (via frontmatter `sources[]`) |
| Adamic-Adar | ×1.5 | Pages sharing common neighbors (weighted by neighbor degree) |
| Type affinity | ×1.0 | Bonus for same page type (entity↔entity, concept↔concept) |

**Graph Visualization (sigma.js + graphology + ForceAtlas2):**
- Node colors by page type or community, sizes scaled by link count (√ scaling)
- Edge thickness and color by relevance weight (green=strong, gray=weak)
- Hover interaction: neighbors stay visible, non-neighbors dim, edges highlight with relevance score label
- Zoom controls (ZoomIn, ZoomOut, Fit-to-screen)
- Position caching prevents layout jumps when data updates
- Legend switches between type counts and community info based on coloring mode

### 5. Louvain Community Detection

Not in the original. Automatic discovery of knowledge clusters using the **Louvain algorithm** (graphology-communities-louvain):

- **Auto-clustering** — discovers which pages naturally group together based on link topology, independent of predefined page types
- **Type / Community toggle** — switch between coloring nodes by page type (entity, concept, source...) or by discovered knowledge cluster
- **Cohesion scoring** — each community scored by intra-edge density (actual edges / possible edges); low-cohesion clusters (< 0.15) flagged with warning
- **12-color palette** — distinct visual separation between clusters
- **Community legend** — shows top node label, member count, and cohesion per cluster

<p align="center">
  <img src="assets/kg_community.jpg" width="100%" alt="Louvain Community Detection">
</p>

### 6. Graph Insights — Surprising Connections & Knowledge Gaps

Not in the original. The system **automatically analyzes graph structure** to surface actionable insights:

**Surprising Connections:**
- Detects unexpected relationships: cross-community edges, cross-type links, peripheral↔hub couplings
- Composite surprise score ranks the most noteworthy connections
- Dismissable — mark connections as reviewed so they don't reappear

**Knowledge Gaps:**
- **Isolated pages** (degree ≤ 1) — pages with few or no connections to the rest of the wiki
- **Sparse communities** (cohesion < 0.15, ≥ 3 pages) — knowledge areas with weak internal cross-references
- **Bridge nodes** (connecting 3+ clusters) — critical junction pages that hold multiple knowledge areas together

**Interactive:**
- Click any insight card to **highlight** corresponding nodes and edges in the graph; click again to deselect
- Knowledge gaps and bridge nodes have a **Deep Research button** — triggers LLM-optimized research with domain-aware topics (reads overview.md + purpose.md for context)
- Research topic shown in **editable confirmation dialog** before starting — user can refine topic and search queries

<p align="center">
  <img src="assets/kg_insights.jpg" width="100%" alt="Graph Insights">
</p>

### 7. Optimized Query Retrieval Pipeline

The original describes a simple query where the LLM reads relevant pages. We built a **multi-phase retrieval pipeline** with optional vector search and budget control:

```
Phase 1: Tokenized Search
  - English: word splitting + stop word removal
  - Chinese: CJK bigram tokenization (每个 → [每个, 个…])
  - Title match bonus (+10 score)
  - Searches both wiki/ and raw/sources/

Phase 1.5: Vector Semantic Search (optional)
  - Embedding via any OpenAI-compatible /v1/embeddings endpoint
  - Stored in LanceDB (Rust backend) for fast ANN retrieval
  - Cosine similarity finds semantically related pages even without keyword overlap
  - Results merged into search: boosts existing matches + adds new discoveries

Phase 2: Graph Expansion
  - Top search results used as seed nodes
  - 4-signal relevance model finds related pages
  - 2-hop traversal with decay for deeper connections

Phase 3: Budget Control
  - Configurable context window: 4K → 1M tokens
  - Proportional allocation: 60% wiki pages, 20% chat history, 5% index, 15% system
  - Pages prioritized by combined search + graph relevance score

Phase 4: Context Assembly
  - Numbered pages with full content (not just summaries)
  - System prompt includes: purpose.md, language rules, citation format, index.md
  - LLM instructed to cite pages by number: [1], [2], etc.
```

**Vector Search** is fully optional — disabled by default, enabled in Settings with independent endpoint, API key, and model configuration. When disabled, the pipeline falls back to tokenized search + graph expansion. Benchmark: overall recall improved from 58.2% to 71.4% with vector search enabled.

### 8. Multi-Conversation Chat with Persistence

The original has a single query interface. We built **full multi-conversation support**:

- **Independent chat sessions** — create, rename, delete conversations
- **Conversation sidebar** — quick switching between topics
- **Per-conversation persistence** — each conversation saved to `.llm-wiki/chats/{id}.json`
- **Configurable history depth** — limit how many messages are sent as context (default: 10)
- **Cited references panel** — collapsible section on each response showing which wiki pages were used, grouped by type with icons
- **Reference persistence** — cited pages stored directly in message data, stable across restarts
- **Regenerate** — re-generate the last response with one click (removes last assistant + user message pair, re-sends)
- **Save to Wiki** — archive valuable answers to `wiki/queries/`, then auto-ingest to extract entities/concepts into the knowledge network

### 9. Rust Backend Chat Agent & Skills

Not in the original. Chat now runs through a Rust backend Agent runtime rather than a browser-only TypeScript loop:

- **Tool-using Agent** — can choose wiki search, source search, graph search, web search, AnyTXT, workspace file tools, approved shell commands, and skill file reads
- **Skill management** — scan project and user skill folders, enable or disable skills, and pick a skill per conversation with `/skill` completion
- **Generated workspace outputs** — files produced by Agent tools are kept under `agent-workspace/`, shown as generated outputs, and can be previewed or opened from the chat
- **User interaction forms** — skills can ask for structured user input such as single choice, multiple choice, or free text without hardcoding skill-specific UI
- **Safer execution model** — project workspace commands can continue smoothly, while external shell commands still require explicit approval

### 10. Thinking / Reasoning Display

Not in the original. For LLMs that emit `<think>` blocks (DeepSeek, QwQ, etc.):

- **Streaming thinking** — rolling 5-line display with opacity fade during generation
- **Collapsed by default** — thinking blocks hidden after completion, click to expand
- **Visual separation** — thinking content shown in distinct style, separate from the main response

### 11. Markdown Rendering: KaTeX Math & Mermaid Diagrams

Not in the original. Rich Markdown rendering across chat and preview:

- **KaTeX rendering** — inline `$...$` and block `$$...$$` formulas rendered via remark-math + rehype-katex
- **Milkdown math plugin** — preview editor renders math natively via @milkdown/plugin-math
- **Auto-detection** — bare `\begin{aligned}` and other LaTeX environments automatically wrapped with `$$` delimiters
- **Unicode fallback** — 100+ symbol mappings (α, ∑, →, ≤, etc.) for simple inline notation outside math blocks
- **Mermaid code blocks** — fenced `mermaid` diagrams render directly as flowcharts, sequence diagrams, and other Mermaid-supported visuals
- **Compact Mermaid errors** — syntax failures are captured inside a small error card instead of spilling raw parser output into the chat

### 12. Review System (Async Human-in-the-Loop)

The original suggests staying involved during ingest. We added an **asynchronous review queue**:

- LLM flags items needing human judgment during ingest
- **Predefined action types**: Create Page, Deep Research, Skip — constrained to prevent LLM hallucination of arbitrary actions
- **Search queries generated at ingest time** — LLM pre-generates optimized web search queries for each review item
- User handles reviews at their convenience — doesn't block ingest

### 13. Deep Research

<p align="center">
  <img src="assets/1-deepresearch.jpg" width="100%" alt="Deep Research">
</p>

Not in the original. When the LLM identifies knowledge gaps:

- **Web search** via Tavily, SerpApi, or SearXNG finds relevant sources with full content extraction (no truncation)
- **Provider-specific configuration** — Tavily and SerpApi use independent API keys; SerpApi supports selectable engines, while SearXNG uses a configured instance URL and search categories
- **Multiple search queries** per topic — LLM-generated at ingest time, optimized for search engines
- **LLM-optimized research topics** — when triggered from Graph Insights, LLM reads overview.md + purpose.md to generate domain-specific topics and queries (not generic keywords)
- **User confirmation dialog** — editable topic and search queries shown for review before research starts
- **LLM synthesizes** findings into a wiki research page with cross-references to existing wiki
- **Thinking display** — `<think>` blocks shown as collapsible sections during synthesis, auto-scroll to latest content
- **Auto-ingest** — research results automatically processed to extract entities/concepts into the wiki
- **Task queue** with 3 concurrent tasks
- **Research Panel** — dedicated sidebar panel with dynamic height, real-time streaming progress

### 14. Browser Extension (Web Clipper)

<p align="center">
  <img src="assets/4-chrome_extension_webclipper.jpg" width="100%" alt="Chrome Extension Web Clipper">
</p>

The original mentions Obsidian Web Clipper. We built a **dedicated Chrome Extension** (Manifest V3):

- **Mozilla Readability.js** for accurate article extraction (strips ads, nav, sidebars)
- **Turndown.js** for HTML → Markdown conversion with table support
- **Project picker** — choose which wiki to clip into (supports multi-project)
- **Local HTTP API** (port 19827, tiny_http) — Extension ↔ App communication; the WebUI reads bridge state from `/api/v1/health` and polls / configures the bridge through the same-origin `/api/v1/clips/*` endpoints, so only the extension needs port 19827 reachable
- **Auto-ingest** — clipped content automatically triggers the two-step ingest pipeline
- **Clip watcher** — polls every 3 seconds for new clips, processes automatically
- **Offline preview** — shows extracted content even when app is not running

### 15. Multi-format Document Support

The original focuses on text/markdown. We support structured extraction preserving document semantics:

| Format | Method |
|--------|--------|
| PDF | Built-in pdfium with file caching; six selectable engines (MinerU, Docling, Marker, PaddleOCR, PyMuPDF, pdfmux) for complex layouts |
| DOCX | docx-rs — headings, bold/italic, lists, tables → structured Markdown |
| PPTX | ZIP + XML — slide-by-slide extraction with heading/list structure |
| XLSX/XLS/ODS | calamine — proper cell types, multi-sheet support, Markdown tables |
| EPUB/MOBI | Electronic book metadata, chapters, and body text → ingest-ready content |
| Images | Native preview (png, jpg, gif, webp, svg, etc.) |
| Video/Audio | Built-in player |
| Web clips | Readability.js + Turndown.js → clean Markdown |

> The PDF engine is selected in **Settings → PDF Parsing Engine**. The built-in **pdfium** engine is the default and needs no configuration. **MinerU** (Cloud or a self-hosted Local API), **Docling**, **Marker**, **PaddleOCR (PP-StructureV3)**, **PyMuPDF** and **pdfmux** are optional. Local engines keep processing on your machine, and extracted images are stored in the project-managed `wiki/media/<source>/<engine>/` directory. If an engine fails, LLM Wiki falls back to the built-in parser.

#### PDF engine selection

| Engine | Models needed | Notes |
|--------|---------------|-------|
| **pdfium** (default) | no | Built-in extractor — fast, zero configuration |
| **MinerU** | no | Cloud API or a self-hosted `mineru-api`; the local service manages its own models (mineru 2.x supports `MINERU_MODEL_SOURCE=modelscope`, which is the China mirror by default) |
| **Docling** (IBM) | yes (~500 MB–1 GB) | Layout + table structure models; one-click download in the settings panel |
| **Marker** | yes (~3 GB) | Surya neural pipeline; slow on CPU — point it at a `marker-api` endpoint to offload the work |
| **PaddleOCR** | yes (~500 MB+) | PP-StructureV3; strong on scanned Chinese documents |
| **PyMuPDF** | no | Fast native text extraction |
| **pdfmux** | only with `[tables]` | Self-healing multi-channel extraction with a per-page confidence score |

Docling and Marker also run against a **remote HTTP endpoint** (`docling-serve` / `marker-api`) — useful when the inference should happen on a GPU machine.

**One-click model download.** The settings panel shows a badge per engine (not installed / models not downloaded / ready) and a **Download models** button. The download source is a global option: the **China mirror** (`hf-mirror.com` for the Hugging Face models, Baidu BOS for PaddleOCR — the default) or the **official source**. The weights land in the engine's own cache directory, so an offline deployment is a matter of copying that directory.

**Switching engines.** The new engine applies to PDFs imported from now on. PDFs that were already ingested keep their old parse until you **re-scan the original sources** — the ingest cache records the engine that produced each entry, so a re-scan re-parses them with the new engine.

### 16. File Deletion with Cascade Cleanup

The original has no deletion mechanism. We added **intelligent cascade deletion**:

- Deleting a source file removes its wiki summary page
- **3-method matching** finds related wiki pages: frontmatter `sources[]` field, source summary page name, frontmatter section references
- **Shared entity preservation** — entity/concept pages linked to multiple sources only have the deleted source removed from their `sources[]` array, not deleted entirely
- **Index cleanup** — removed pages are purged from index.md
- **Wikilink cleanup** — dead `[[wikilinks]]` to deleted pages are removed from remaining wiki pages

### 17. Configurable Context Window

Not in the original. Users can configure how much context the LLM receives:

- **Slider from 4K to 1M tokens** — adapts to different LLM capabilities
- **Proportional budget allocation** — larger windows get proportionally more wiki content
- **60/20/5/15 split** — wiki pages / chat history / index / system prompt

### 18. Cross-Platform Compatibility

The original is platform-agnostic (abstract pattern). We handle concrete cross-platform concerns:

- **Path normalization** — unified `normalizePath()` used across 22+ files, backslash → forward slash
- **Unicode-safe string handling** — char-based slicing instead of byte-based (prevents crashes on CJK filenames)
- **Browser WebUI** — headless service + default browser on macOS, Windows, Linux
- **Cross-platform launch scripts** — `start.bat` (Windows) and `start.sh` (macOS / Linux) start the service and open the WebUI

### 19. Other Additions

- **i18n** — English + Chinese interface (react-i18next)
- **Settings persistence** — LLM provider, API key, model, context size, language saved in server-side app state
- **Obsidian config** — auto-generated `.obsidian/` directory with recommended settings
- **Markdown rendering** — GFM tables with borders, proper code blocks, wikilink processing in chat and preview
- **Multi-provider LLM support** — OpenAI, Anthropic, Google, Ollama, Custom — each with provider-specific streaming and headers
- **Configurable LLM timeout** — adjust request timeouts for slow local models and long-running operations
- **Configurable Firecrawl** — optional API key and custom Base URL for hosted or self-hosted services
- **Collapsible file sidebar** — collapse Knowledge/Files navigation while preserving its state
- **Project maintenance** — ZIP export/import for migration and deterministic `wiki/index.md` rebuilding
- **dataVersion signaling** — graph and UI automatically refresh when wiki content changes

## Tech Stack

| Layer | Technology |
|-------|-----------|
| Runtime | Python headless service (FastAPI) + browser WebUI |
| Frontend | React 19 + TypeScript + Vite |
| UI | shadcn/ui + Tailwind CSS v4 |
| Editor | Milkdown (ProseMirror-based WYSIWYG) |
| Graph | sigma.js + graphology + ForceAtlas2 |
| Search | Tokenized search + graph relevance + optional vector (LanceDB) |
| Vector DB | LanceDB (Python, embedded, optional) |
| Documents | pdf-extract + MinerU Cloud/Local + docx-rs + calamine + EPUB/MOBI extraction |
| i18n | react-i18next |
| State | Zustand |
| LLM | Streaming fetch (OpenAI, Anthropic, Google, Ollama, Custom) |
| Web Search | Tavily, SerpApi, SearXNG JSON API |

## Installation

### Launch with start.bat / start.sh

Prerequisites: Node.js 20+, Python 3.12, uv. No desktop installers are provided.

```bash
git clone https://github.com/nashsu/llm_wiki.git
cd llm_wiki
npm install
npm --prefix mcp-server ci && npm run mcp:build   # optional MCP server
uv sync
```

Start the local service from the project root; it serves the WebUI at `http://127.0.0.1:19828` and opens your default browser:

```bash
./start.sh    # macOS / Linux — Ctrl+C to stop
start.bat     # Windows — close the console window to stop
```

Both scripts run `npm run build:no-typecheck` first (installing dependencies automatically if `node_modules/` is missing), building the WebUI and the background ingest worker. Set `LLM_WIKI_SKIP_BUILD=1` to reuse existing `dist/` and `dist-worker/` builds.

The Python service supervises `node dist-worker/index.mjs`; keep Node.js installed at runtime, not just during the build. Ingest commands are stored on disk while the worker is offline, and the WebUI does not execute them as a fallback. To rebuild only the worker, run `npm run build:worker`. Research, deduplication, and browser source/clip watchers are not moved to the worker by this change.

### Chrome Extension

1. Open `chrome://extensions`
2. Enable "Developer mode"
3. Click "Load unpacked"
4. Select the `extension/` directory
5. Clip the current page with `Alt+Shift+L` (`Command+Shift+L` on macOS). Customize it at `chrome://extensions/shortcuts`.

## Quick Start

1. Launch the app → Create a new project (choose a template)
2. Go to **Settings** → Configure your LLM provider (API key + model)
3. Optional: configure **Web Search** providers and source folder auto-watch in Settings
4. Go to **Sources** → Import documents (PDF, DOCX, MD, etc.)
5. Watch the **Activity Panel** — LLM automatically builds wiki pages
6. Use **Chat** to query your knowledge base
7. Browse the **Knowledge Graph** to see connections
8. Check **Review** for items needing your attention
9. Run **Lint** periodically to maintain wiki health

## Local HTTP API + MCP Server + AI Agent Skill

LLM Wiki ships a built-in local HTTP API at `http://127.0.0.1:19828` (token-protected, `127.0.0.1`-only) so external tools — including AI agents like **Claude Code**, **Codex**, or any HTTP-capable script — can query your wiki:

- `GET /api/v1/health` — server status (no auth); also reports the Web Clipper bridge as `clip.status` / `clip.port`
- `GET /api/v1/projects` — list projects
- `GET /api/v1/projects/{id}/files` / `files/content` — read files and content
- `GET /api/v1/projects/{id}/wiki/pages-index` — batch-read every wiki page's path and an 8 KB head (frontmatter + first heading) for the sidebar tree; skips `index.md`, `log.md`, hidden directories and symlinks
- `GET /api/v1/projects/{id}/ingest/traces` — latest full ingest trace snapshot per task for session rehydration
- `GET /api/v1/clips/pending`, `POST /api/v1/clips/project`, `POST /api/v1/clips/projects` — same-origin access to the Web Clipper bridge's pending queue and project selection
- `GET /api/v1/projects/{id}/reviews?status=unresolved` — export Review tab items for wiki maintenance (`status`: `unresolved`, `resolved`, or `all`; optional `type` and `limit`)
- `PATCH /api/v1/projects/{id}/reviews/{reviewId}` — update one Review item (JSON body `{ "resolved": true, "action": "label" }`; `resolved` defaults to true, pass false to reopen)
- `POST /api/v1/projects/{id}/reviews/resolve` — bulk-resolve Review items (JSON body `{ "ids": [...], "action": "label" }`), returns `{ resolved, notFound, count }`; the Review tab's Refresh button re-reads the result from disk
- `POST /api/v1/projects/{id}/search` — **hybrid** retrieval (keyword + vector) returning `mode`, `tokenHits`, `vectorHits`, per-result `vectorScore`
- `POST /api/v1/projects/{id}/chat` — backend Agent chat endpoint for wiki/source/web/AnyTXT retrieval. JSON requests remain non-streaming by default; send `"stream": true` or `Accept: text/event-stream` for SSE events (`meta`, incremental `agent`, then `done`, `cancelled`, or `error`). The terminal `done` frame contains the complete aggregate response, so clients should not render both message deltas and the final message as separate answers. `mode: "deep"` broadens evidence collection, while the full Deep Research workspace remains available in the WebUI
- `GET /api/v1/projects/{id}/graph` — wikilinks graph; supports `q`, `nodeType`, `limit` (max 1000), `offset`, and `edgeScope=page|filtered`, and returns `totalCount` / `hasMore` for large projects
- `POST /api/v1/projects/{id}/sources/rescan` — trigger a backend rescan
- `POST /api/v1/projects/{id}/pages/embed` — index one externally created or updated `wiki/*.md` page without rebuilding the whole vector database

Enable the API, generate a token, and choose whether local unauthenticated access is allowed in **Settings → API + MCP**.

For MCP-compatible clients, LLM Wiki also includes a local MCP server in `mcp-server/`. After building it with `npm run mcp:build`, **Settings → API + MCP** shows a copyable MCP client configuration with the correct local path for your machine. The MCP tools call the same API surface, so agent clients can list projects, read files, export unresolved Review items, run hybrid search, inspect the graph, trigger source rescans, and call the same Rust backend Agent chat endpoint without custom HTTP glue code.

### Plug your AI agent in with one command

A ready-made **agent skill** for LLM Wiki lives in its own repo. Install it into Claude Code / Codex / any skills-compatible runtime:

```bash
npx skills add https://github.com/nashsu/llm_wiki_skill.git --skill llm-wiki
```

After install, the agent can answer prompts like "what does my LLM Wiki say about X", "search my 知识库 for Y", "show the neighborhood of node Z in my wiki graph", and "rescan my wiki sources" by talking to your locally-running app — read-only by default, citing wiki page paths so you can verify in-app.

- **Skill repo**: <https://github.com/nashsu/llm_wiki_skill>
- **Trigger discipline**: it intentionally does **not** trigger on generic "search my notes" / "check my Obsidian / Notion / Logseq" — only when you explicitly name LLM Wiki / `my wiki` / `知识库`.

## Project Structure

```
my-wiki/
├── purpose.md              # Goals, key questions, research scope
├── schema.md               # Wiki structure rules, page types
├── raw/
│   ├── sources/            # Uploaded documents (immutable)
│   └── assets/             # Local images
├── wiki/
│   ├── index.md            # Content catalog
│   ├── log.md              # Operation history
│   ├── overview.md         # Global summary (auto-updated)
│   ├── entities/           # People, organizations, products
│   ├── concepts/           # Theories, methods, techniques
│   ├── sources/            # Source summaries
│   ├── queries/            # Saved chat answers + research
│   ├── synthesis/          # Cross-source analysis
│   └── comparisons/        # Side-by-side comparisons
├── .obsidian/              # Obsidian vault config (auto-generated)
└── .llm-wiki/              # App config, chat history, review items
```

## Star History

<a href="https://www.star-history.com/?repos=nashsu%2Fllm_wiki&type=date&legend=top-left">
 <picture>
   <source media="(prefers-color-scheme: dark)" srcset="https://api.star-history.com/chart?repos=nashsu/llm_wiki&type=date&theme=dark&legend=top-left" />
   <source media="(prefers-color-scheme: light)" srcset="https://api.star-history.com/chart?repos=nashsu/llm_wiki&type=date&legend=top-left" />
   <img alt="Star History Chart" src="https://api.star-history.com/chart?repos=nashsu/llm_wiki&type=date&legend=top-left" />
 </picture>
</a>

## License

This project is licensed under the **GNU General Public License v3.0** — see [LICENSE](LICENSE) for details.
