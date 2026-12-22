import { builtinModules } from "node:module"
import path from "node:path"
import { defineConfig } from "vite"
import { workerAliases } from "./scripts/worker-aliases.mjs"

const nodeBuiltins = new Set([...builtinModules, ...builtinModules.map((m) => `node:${m}`)])

/**
 * Standalone headless Node worker bundle.
 *
 * Unlike the WebUI bundle, this entry must not pull React/Zustand/Tauri into
 * the worker graph. `scripts/audit-worker-imports.mjs` enforces that boundary.
 */
export default defineConfig({
  // The runtime image contains Node, not node_modules. Bundle package
  // dependencies while keeping Node's built-in modules external.
  ssr: { noExternal: true },
  resolve: {
    alias: [
      ...workerAliases(import.meta.dirname),
      { find: "@", replacement: path.resolve(import.meta.dirname, "./src") },
    ],
  },
  build: {
    outDir: "dist-worker",
    emptyOutDir: true,
    minify: false,
    sourcemap: true,
    target: "node20",
    ssr: true,
    lib: {
      entry: path.resolve(import.meta.dirname, "./scripts/ingest-worker.ts"),
      formats: ["es"],
      fileName: () => "index.mjs",
    },
    rollupOptions: {
      external: (id) => nodeBuiltins.has(id) || id.startsWith("node:"),
      output: { entryFileNames: "index.mjs" },
    },
  },
})
