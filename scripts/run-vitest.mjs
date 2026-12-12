#!/usr/bin/env node
// Thin Vitest launcher. On Windows, Vitest resolves its own runner modules
// from the process working directory, and a lower-cased drive letter
// (`g:/...` instead of `G:/...` — e.g. a shell started by a tool or a script
// that built the path by hand) makes it load `@vitest/runner` twice under two
// URL spellings. The copy that `describe`/`it` then use has an uninitialized
// runner, and every test file dies before a single test runs with
// "Cannot read properties of undefined (reading 'config')" or
// "Vitest failed to find the runner" — even though the code is fine
// (vitest-dev/vitest#5251).
//
// Normalizing the drive letter before spawning keeps the run working from any
// shell. On POSIX the replace is a no-op.
import { spawnSync } from "node:child_process"
import path from "node:path"

const cwd = path
  .resolve(process.cwd())
  .replace(/^[a-z]:/, (drive) => drive.toUpperCase())

const result = spawnSync("npx", ["vitest", ...process.argv.slice(2)], {
  cwd,
  stdio: "inherit",
  // `shell` is required on Windows so `npx` resolves to `npx.cmd`.
  shell: true,
})

process.exit(result.status ?? 1)
