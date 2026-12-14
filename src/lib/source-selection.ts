import type { FileNode } from "@/types/wiki"
import { normalizePath } from "@/lib/path-utils"

/**
 * Pure derivation helpers for the multi-select state of the Raw Sources tree.
 *
 * The selection is a flat `Set<normalized absolute file path>`. Folders are
 * never stored directly — a folder checkbox is always derived from its
 * children (checked when every descendant file is selected, indeterminate when
 * only some are). That keeps the state consistent after a tree refresh and
 * makes "select folder" = "select every file inside".
 */
export type SourceCheckState = "checked" | "indeterminate" | "unchecked"
export type SourceSelection = ReadonlySet<string>

function key(path: string): string {
  return normalizePath(path)
}

/** Every file path in a tree, depth-first (folder order preserved). */
export function collectFilePaths(nodes: readonly FileNode[]): string[] {
  const out: string[] = []
  const visit = (node: FileNode): void => {
    if (node.is_dir) {
      for (const child of node.children ?? []) visit(child)
      return
    }
    out.push(key(node.path))
  }
  for (const node of nodes) visit(node)
  return out
}

/** Every file path inside one folder (the folder itself excluded). */
export function folderFilePaths(folder: FileNode): string[] {
  return collectFilePaths(folder.is_dir ? folder.children ?? [] : [])
}

/** Check state of a set of paths against the selection. */
export function checkStateForPaths(
  paths: readonly string[],
  selection: SourceSelection,
): SourceCheckState {
  if (paths.length === 0) return "unchecked"
  let selected = 0
  for (const path of paths) {
    if (selection.has(key(path))) selected++
  }
  if (selected === 0) return "unchecked"
  return selected === paths.length ? "checked" : "indeterminate"
}

export function folderCheckState(folder: FileNode, selection: SourceSelection): SourceCheckState {
  return checkStateForPaths(folderFilePaths(folder), selection)
}

/** Check state of a whole (possibly search-filtered) tree. */
export function treeCheckState(
  nodes: readonly FileNode[],
  selection: SourceSelection,
): SourceCheckState {
  return checkStateForPaths(collectFilePaths(nodes), selection)
}

function withPaths(
  selection: SourceSelection,
  paths: readonly string[],
  selected: boolean,
): Set<string> {
  const next = new Set(selection)
  let changed = false
  for (const path of paths) {
    const normalized = key(path)
    if (selected) {
      if (!next.has(normalized)) {
        next.add(normalized)
        changed = true
      }
    } else if (next.delete(normalized)) {
      changed = true
    }
  }
  // Preserve identity when nothing changed so React bails out of the update.
  if (!changed) return selection instanceof Set ? selection : new Set(selection)
  return next
}

export function setFileSelected(
  selection: SourceSelection,
  path: string,
  selected: boolean,
): Set<string> {
  return withPaths(selection, [path], selected)
}

export function setSelectionForPaths(
  selection: SourceSelection,
  paths: readonly string[],
  selected: boolean,
): Set<string> {
  return withPaths(selection, paths, selected)
}

export function setSelectionForFolder(
  selection: SourceSelection,
  folder: FileNode,
  selected: boolean,
): Set<string> {
  return withPaths(selection, folderFilePaths(folder), selected)
}

export function setSelectionForTree(
  selection: SourceSelection,
  nodes: readonly FileNode[],
  selected: boolean,
): Set<string> {
  return withPaths(selection, collectFilePaths(nodes), selected)
}

/**
 * Drop selected paths that no longer exist in the tree (external delete, a
 * refreshed listing, a filter that hides them). Returns the same Set instance
 * when nothing changed.
 */
export function pruneSelection(selection: SourceSelection, nodes: readonly FileNode[]): Set<string> {
  if (selection.size === 0) return selection instanceof Set ? selection : new Set(selection)
  const live = new Set(collectFilePaths(nodes))
  let changed = false
  const next = new Set<string>()
  for (const path of selection) {
    if (live.has(path)) next.add(path)
    else changed = true
  }
  if (!changed) return selection instanceof Set ? selection : next
  return next
}

/** Selected paths that still exist in the tree, in tree order. */
export function orderSelectedPaths(
  nodes: readonly FileNode[],
  selection: SourceSelection,
): string[] {
  return collectFilePaths(nodes).filter((path) => selection.has(path))
}

/** Number of selected files that are still present in the tree. */
export function countSelectedInTree(
  nodes: readonly FileNode[],
  selection: SourceSelection,
): number {
  return orderSelectedPaths(nodes, selection).length
}

/**
 * Top-most folders whose entire file set is selected — used to tell the user
 * how many directories a batch removal covers. Nested folders are folded into
 * their selected ancestor so the count matches what the user sees selected.
 */
export function countFullySelectedFolders(
  nodes: readonly FileNode[],
  selection: SourceSelection,
): number {
  let count = 0
  const visit = (node: FileNode): void => {
    if (!node.is_dir) return
    const paths = folderFilePaths(node)
    if (paths.length > 0 && checkStateForPaths(paths, selection) === "checked") {
      count++
      return
    }
    for (const child of node.children ?? []) visit(child)
  }
  for (const node of nodes) visit(node)
  return count
}
