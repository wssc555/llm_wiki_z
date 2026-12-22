import { readFile, stat } from "node:fs/promises"
import { builtinModules, createRequire } from "node:module"
import path from "node:path"
import { fileURLToPath } from "node:url"
import ts from "typescript"
import { workerAliases } from "./worker-aliases.mjs"

const root = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..")
const aliases = [...workerAliases(root), { find: /^@\//, replacement: `${root}/src/` }]
const builtins = new Set([...builtinModules, ...builtinModules.map((name) => `node:${name}`)])
const forbidden = /^(?:react(?:-dom)?(?:\/|$)|zustand(?:\/|$)|@tauri-apps\/)/
const visited = new Set()
const violations = []
const packages = new Set()

async function exists(file) { try { return (await stat(file)).isFile() } catch { return false } }

async function walk(file, chain) {
  if (visited.has(file)) return
  visited.add(file)
  const source = ts.createSourceFile(file, await readFile(file, "utf8"), ts.ScriptTarget.Latest, true)
  const imports = []
  function visit(node) {
    if (ts.isImportDeclaration(node) && !node.importClause?.isTypeOnly) {
      const clause = node.importClause
      const named = clause?.namedBindings
      const onlyTypes = !clause?.name && named && ts.isNamedImports(named)
        && named.elements.length > 0 && named.elements.every((element) => element.isTypeOnly)
      if (!onlyTypes) imports.push(node.moduleSpecifier.text)
    }
    if (ts.isExportDeclaration(node) && !node.isTypeOnly && node.moduleSpecifier) {
      const named = node.exportClause
      if (!named || !ts.isNamedExports(named) || !named.elements.every((element) => element.isTypeOnly)) imports.push(node.moduleSpecifier.text)
    }
    if (ts.isCallExpression(node) && node.expression.kind === ts.SyntaxKind.ImportKeyword) {
      if (!node.arguments[0] || !ts.isStringLiteral(node.arguments[0])) violations.push(`Nonliteral dynamic import in ${file}`)
      else imports.push(node.arguments[0].text)
    }
    if (ts.isCallExpression(node) && ts.isIdentifier(node.expression) && node.expression.text === "require") {
      if (!node.arguments[0] || !ts.isStringLiteral(node.arguments[0])) violations.push(`Nonliteral require in ${file}`)
      else imports.push(node.arguments[0].text)
    }
    if (ts.isImportEqualsDeclaration(node) && !node.isTypeOnly && ts.isExternalModuleReference(node.moduleReference)) {
      const expression = node.moduleReference.expression
      if (expression && ts.isStringLiteral(expression)) imports.push(expression.text)
    }
    ts.forEachChild(node, visit)
  }
  visit(source)
  for (const specifier of imports) {
    if (forbidden.test(specifier)) { violations.push([...chain, file, specifier].join(" -> ")); continue }
    if (builtins.has(specifier) || specifier.startsWith("node:")) continue
    let target = specifier
    const alias = aliases.find(({ find }) => find.test(target))
    if (alias) target = target.replace(alias.find, alias.replacement)
    if (target.startsWith(".")) target = path.resolve(path.dirname(file), target)
    if (!path.isAbsolute(target)) {
      packages.add(target)
      // Package source is still audited, including transitive package imports.
      try { target = createRequire(file).resolve(target) }
      catch { violations.push(`Cannot resolve ${specifier} from ${file}`); continue }
    }
    const candidates = [target, `${target}.ts`, `${target}.tsx`, `${target}.js`, `${target}.mjs`, path.join(target, "index.ts"), path.join(target, "index.js")]
    let resolved
    for (const candidate of candidates) if (await exists(candidate)) { resolved = candidate; break }
    if (!resolved) { violations.push(`Cannot resolve ${specifier} from ${file}`); continue }
    if (/\.[cm]?json$/.test(resolved)) continue
    if (/[/\\]src[/\\]stores[/\\]/.test(resolved) || /[/\\]transport[/\\]http\.ts$/.test(resolved)) {
      violations.push([...chain, file, resolved].join(" -> ")); continue
    }
    await walk(resolved, [...chain, file])
  }
}

await walk(path.join(root, "scripts/ingest-worker.ts"), [])
if (violations.length) {
  console.error(`Worker import audit failed:\n${violations.join("\n")}`)
  process.exitCode = 1
} else console.log(`Worker import audit passed: ${visited.size} modules; packages: ${[...packages].sort().join(", ") || "none"}`)
