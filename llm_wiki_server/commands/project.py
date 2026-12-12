"""Project scaffolding — Python port of ``src-tauri/src/commands/project.rs``.

Only the two operations the WebUI can still trigger survive the shell removal:
``create_project`` (scaffold a new wiki) and ``open_project`` (validate + return
the name/path). File contents are byte-identical to the Rust side so a project
created by either implementation looks the same, including the ``.obsidian``
compatibility config.
"""

from __future__ import annotations

import contextlib
import os
from datetime import date
from pathlib import Path

#: Directories every wiki project has.
PROJECT_DIRS = (
    "raw/sources",
    "raw/assets",
    "wiki/entities",
    "wiki/concepts",
    "wiki/sources",
    "wiki/queries",
    "wiki/comparisons",
    "wiki/synthesis",
)

_SCHEMA_MD = """# Wiki Schema

## Page Types

| Type | Directory | Purpose |
|------|-----------|---------|
| entity | wiki/entities/ | Named things (models, companies, people, datasets) |
| concept | wiki/concepts/ | Ideas, techniques, phenomena |
| source | wiki/sources/ | Papers, articles, talks, blog posts |
| query | wiki/queries/ | Open questions under investigation |
| comparison | wiki/comparisons/ | Side-by-side analysis of related entities |
| synthesis | wiki/synthesis/ | Cross-cutting summaries and conclusions |

## Naming Conventions

- Files: `kebab-case.md`
- Entities: match official name where possible (e.g., `gpt-4.md`, `openai.md`)
- Concepts: descriptive noun phrases (e.g., `chain-of-thought.md`)
- Sources: `author-year-slug.md` (e.g., `wei-2022-chain-of-thought.md`)
- Queries: question as slug (e.g., `does-scale-improve-reasoning.md`)

## Frontmatter

All pages must include YAML frontmatter:

```yaml
---
type: entity | concept | source | query | comparison | synthesis | overview
title: Human-readable title
tags: []
related: []
created: YYYY-MM-DD
updated: YYYY-MM-DD
---
```

Source pages also include:
```yaml
authors: []
year: YYYY
url: ""
venue: ""
```

## Index Format

`wiki/index.md` lists all pages grouped by type. Each entry:
```
- [[page-slug]] — one-line description
```

## Log Format

`wiki/log.md` records research activity in reverse chronological order:
```
## YYYY-MM-DD

- Action taken / finding noted
```

## Cross-referencing Rules

- Use `[[page-slug]]` syntax to link between wiki pages
- Every entity and concept should appear in `wiki/index.md`
- Queries link to the sources and concepts they draw on
- Synthesis pages cite all contributing sources via `related:`

## Contradiction Handling

When sources contradict each other:
1. Note the contradiction in the relevant concept or entity page
2. Create or update a query page to track the open question
3. Link both sources from the query page
4. Resolve in a synthesis page once sufficient evidence exists
"""

_PURPOSE_MD = """# Project Purpose

## Goal

<!-- What are you trying to understand or build? -->

## Key Questions

<!-- List the primary questions driving this research -->

1.
2.
3.

## Scope

<!-- What is in scope? What is explicitly out of scope? -->

**In scope:**
-

**Out of scope:**
-

## Thesis

<!-- Your current working hypothesis or conclusion (update as research progresses) -->

> TBD
"""

_INDEX_MD = """# Wiki Index

## Entities

## Concepts

## Sources

## Queries

## Comparisons

## Synthesis
"""

_LOG_MD_TEMPLATE = """# Research Log

## {today}

- Project created
"""

_OVERVIEW_MD = """---
type: overview
title: Project Overview
tags: []
related: []
---

# Overview

<!-- Provide a high-level summary of what this wiki covers and its current state. Update regularly as understanding deepens. -->
"""

_OBSIDIAN_APP = """{
  "attachmentFolderPath": "raw/assets",
  "userIgnoreFilters": [
    ".cache",
    ".llm-wiki",
    ".superpowers"
  ],
  "useMarkdownLinks": false,
  "newLinkFormat": "shortest",
  "showUnsupportedFiles": false
}"""

_OBSIDIAN_APPEARANCE = """{
  "baseFontSize": 16,
  "theme": "obsidian"
}"""

_OBSIDIAN_CORE_PLUGINS = """{
  "file-explorer": true,
  "global-search": true,
  "graph": true,
  "backlink": true,
  "tag-pane": true,
  "page-preview": true,
  "outgoing-link": true,
  "starred": true
}"""


def write_file_inner(path: Path, contents: str) -> None:
    """Create parents then write UTF-8 text (Rust ``write_file_inner``)."""
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
    except OSError as err:
        raise RuntimeError(f"Failed to create parent dirs for '{path}': {err}") from err
    try:
        path.write_text(contents, encoding="utf-8", newline="")
    except OSError as err:
        raise RuntimeError(f"Failed to write file '{path}': {err}") from err


def create_project(name: str, path: str) -> dict[str, str]:
    """Scaffold ``path/name`` and return ``{"name", "path"}``.

    Raises ``RuntimeError`` when the target exists or a directory cannot be
    created — the API layer maps that to HTTP 400 with the same message the
    Rust server produced.
    """
    root = Path(path) / name
    if root.exists():
        raise RuntimeError(f"Directory already exists: '{root}'")

    for directory in PROJECT_DIRS:
        try:
            (root / directory).mkdir(parents=True, exist_ok=True)
        except OSError as err:
            raise RuntimeError(f"Failed to create directory '{directory}': {err}") from err

    write_file_inner(root / "schema.md", _SCHEMA_MD)
    write_file_inner(root / "purpose.md", _PURPOSE_MD)
    write_file_inner(root / "wiki" / "index.md", _INDEX_MD)
    write_file_inner(
        root / "wiki" / "log.md", _LOG_MD_TEMPLATE.format(today=date.today().isoformat())
    )
    write_file_inner(root / "wiki" / "overview.md", _OVERVIEW_MD)

    try:
        (root / ".obsidian").mkdir(parents=True, exist_ok=True)
    except OSError as err:
        raise RuntimeError(f"Failed to create .obsidian: {err}") from err
    write_file_inner(root / ".obsidian" / "app.json", _OBSIDIAN_APP)
    write_file_inner(root / ".obsidian" / "appearance.json", _OBSIDIAN_APPEARANCE)
    write_file_inner(root / ".obsidian" / "core-plugins.json", _OBSIDIAN_CORE_PLUGINS)

    return {"name": name, "path": str(root).replace("\\", "/")}


def validate_wiki_project_root(root: Path) -> None:
    if not root.exists():
        raise RuntimeError(f"Path does not exist: '{root}'")
    if not root.is_dir():
        raise RuntimeError(f"Path is not a directory: '{root}'")
    if not (root / "schema.md").exists():
        raise RuntimeError(f"Not a valid wiki project (missing schema.md): '{root}'")
    if not (root / "wiki").is_dir():
        raise RuntimeError(f"Not a valid wiki project (missing wiki/ directory): '{root}'")


def open_project(path: str) -> dict[str, str]:
    """Validate a wiki root and return its display name (forward-slash path)."""
    root = Path(path)
    validate_wiki_project_root(root)
    name = root.name or "Unknown"
    return {"name": name, "path": path.replace("\\", "/")}


def default_project_id(root: Path) -> str | None:
    """``.llm-wiki/project.json`` → ``id`` (the registry key the UI uses)."""
    try:
        import json

        raw = (root / ".llm-wiki" / "project.json").read_text(encoding="utf-8")
        parsed = json.loads(raw)
    except (OSError, ValueError):
        return None
    value = parsed.get("id") if isinstance(parsed, dict) else None
    return value if isinstance(value, str) else None


def ensure_default_ignores(root: Path) -> None:
    """Best-effort: keep ``.llm-wiki`` out of git-less project copies."""
    with contextlib.suppress(OSError):
        (root / ".llm-wiki").mkdir(parents=True, exist_ok=True)


def path_norm(path: str) -> str:
    """Forward slashes, no trailing slash — Rust ``normalize_path``."""
    return path.replace("\\", "/").rstrip("/")


def paths_match(left: str, right: str) -> bool:
    left_n, right_n = path_norm(left), path_norm(right)
    if os.name == "nt":
        return left_n.casefold() == right_n.casefold()
    return left_n == right_n
