import { describe, expect, it } from "vitest"
import type { FileNode } from "@/types/wiki"
import {
  checkStateForPaths,
  collectFilePaths,
  countFullySelectedFolders,
  countSelectedInTree,
  folderCheckState,
  folderFilePaths,
  orderSelectedPaths,
  pruneSelection,
  setFileSelected,
  setSelectionForFolder,
  setSelectionForTree,
  treeCheckState,
} from "./source-selection"

const ROOT = "/project/raw/sources"

const FILE = (rel: string): FileNode => ({ name: rel.split("/").pop()!, path: `${ROOT}/${rel}`, is_dir: false })

const TREE: FileNode[] = [
  {
    name: "Books",
    path: `${ROOT}/Books`,
    is_dir: true,
    children: [
      FILE("Books/BookA.md"),
      {
        name: "Sub",
        path: `${ROOT}/Books/Sub`,
        is_dir: true,
        children: [FILE("Books/Sub/BookB.md")],
      },
    ],
  },
  FILE("notes.txt"),
]

const BOOK_A = `${ROOT}/Books/BookA.md`
const BOOK_B = `${ROOT}/Books/Sub/BookB.md`
const NOTES = `${ROOT}/notes.txt`

describe("collectFilePaths / folderFilePaths", () => {
  it("walks the tree depth-first in display order", () => {
    expect(collectFilePaths(TREE)).toEqual([BOOK_A, BOOK_B, NOTES])
  })

  it("expands a folder to its whole subtree", () => {
    expect(folderFilePaths(TREE[0])).toEqual([BOOK_A, BOOK_B])
  })

  it("returns no paths for a file node or an empty folder", () => {
    expect(folderFilePaths(FILE("notes.txt"))).toEqual([])
    expect(folderFilePaths({ name: "Empty", path: `${ROOT}/Empty`, is_dir: true, children: [] })).toEqual([])
  })
})

describe("check state derivation", () => {
  it("is unchecked when nothing is selected, checked when everything is", () => {
    expect(checkStateForPaths([BOOK_A, BOOK_B], new Set())).toBe("unchecked")
    expect(checkStateForPaths([BOOK_A, BOOK_B], new Set([BOOK_A, BOOK_B]))).toBe("checked")
  })

  it("reports indeterminate for a partial selection", () => {
    expect(checkStateForPaths([BOOK_A, BOOK_B], new Set([BOOK_A]))).toBe("indeterminate")
  })

  it("treats a file-less folder as unchecked", () => {
    const empty: FileNode = { name: "Empty", path: `${ROOT}/Empty`, is_dir: true, children: [] }
    expect(folderCheckState(empty, new Set([BOOK_A]))).toBe("unchecked")
  })

  it("derives folder state from its descendants, not from the folder path itself", () => {
    const folder = TREE[0]
    expect(folderCheckState(folder, new Set([BOOK_A, BOOK_B]))).toBe("checked")
    // Selecting the folder's own path must not mark it checked.
    expect(folderCheckState(folder, new Set([folder.path]))).toBe("unchecked")
  })

  it("derives the select-all state from the visible (filtered) tree only", () => {
    const visible = [FILE("books-only.md")]
    expect(treeCheckState(visible, new Set([`${ROOT}/books-only.md`, NOTES]))).toBe("checked")
    expect(treeCheckState(TREE, new Set([`${ROOT}/books-only.md`]))).toBe("unchecked")
  })
})

describe("selection mutations", () => {
  it("selects and clears a single file", () => {
    const selected = setFileSelected(new Set(), BOOK_A, true)
    expect(selected).toEqual(new Set([BOOK_A]))
    expect(setFileSelected(selected, BOOK_A, false)).toEqual(new Set())
  })

  it("normalizes separators so backslash paths match forward-slash keys", () => {
    const selected = setFileSelected(new Set(), BOOK_A.replace(/\//g, "\\"), true)
    expect(selected.has(BOOK_A)).toBe(true)
  })

  it("selecting a folder selects its whole subtree, clearing it removes only those files", () => {
    const selected = setSelectionForFolder(new Set([NOTES]), TREE[0], true)
    expect(selected).toEqual(new Set([BOOK_A, BOOK_B, NOTES]))
    expect(setSelectionForFolder(selected, TREE[0], false)).toEqual(new Set([NOTES]))
  })

  it("select-all applies to the passed (visible) tree, never to hidden siblings", () => {
    const filtered: FileNode[] = [{ ...TREE[0], children: [FILE("Books/BookA.md")] }]
    const selected = setSelectionForTree(new Set(), filtered, true)
    expect(selected).toEqual(new Set([BOOK_A]))
  })

  it("returns the same Set instance only when the selection did not change", () => {
    const selected = new Set([BOOK_A])
    expect(setFileSelected(selected, BOOK_A, true)).toBe(selected)
    expect(setFileSelected(selected, BOOK_A, false)).not.toBe(selected)
    expect(setFileSelected(selected, BOOK_B, true)).not.toBe(selected)
  })
})

describe("pruneSelection", () => {
  it("drops selected paths that vanished from the tree", () => {
    const selected = new Set([BOOK_A, "/project/raw/sources/gone.md"])
    expect(pruneSelection(selected, TREE)).toEqual(new Set([BOOK_A]))
  })

  it("returns the same instance when every path still exists", () => {
    const selected = new Set([BOOK_A, NOTES])
    expect(pruneSelection(selected, TREE)).toBe(selected)
  })

  it("leaves an empty selection untouched", () => {
    const selected = new Set<string>()
    expect(pruneSelection(selected, TREE)).toBe(selected)
  })
})

describe("selection ordering and counts", () => {
  it("orders selected paths by tree order, not by click order", () => {
    const selected = new Set([NOTES, BOOK_B])
    expect(orderSelectedPaths(TREE, selected)).toEqual([BOOK_B, NOTES])
  })

  it("counts only selections that still exist in the tree", () => {
    expect(countSelectedInTree(TREE, new Set([BOOK_A, "/project/raw/sources/gone.md"]))).toBe(1)
  })

  it("counts top-most fully selected folders, folding nested selections into the ancestor", () => {
    expect(countFullySelectedFolders(TREE, new Set([BOOK_A, BOOK_B]))).toBe(1)
    expect(countFullySelectedFolders(TREE, new Set([BOOK_A, BOOK_B, NOTES]))).toBe(1)
    expect(countFullySelectedFolders(TREE, new Set([BOOK_A]))).toBe(0)
  })
})
