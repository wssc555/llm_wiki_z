#!/usr/bin/env python3
"""§4.1 gate: can Python read *and* write the Lance data Rust already wrote?

The Rust server (`lancedb 0.27` crate) owns `{project}/.llm-wiki/lancedb`.
The Python rewrite (`lancedb>=0.30` / `pylance`) must open the same directory,
see the same schema, and round-trip writes without corrupting it. This script
answers that question before any porting work starts and prints a checklist you
can paste into the migration log.

Usage
-----
    # verify a real project (works on a temp copy, originals untouched)
    uv run python scripts/verify_lance_compat.py /path/to/project

    # verify a bare lancedb directory instead of a project root
    uv run python scripts/verify_lance_compat.py --db /path/to/project/.llm-wiki/lancedb

    # write straight into the dataset (do this only on a disposable project)
    uv run python scripts/verify_lance_compat.py /path/to/project --in-place

Exit codes: 0 = compatible, 1 = incompatible / failed check, 2 = nothing to check.
Never touches the Rust binary, never re-indexes, never rebuilds the project.
"""

from __future__ import annotations

import argparse
import json
import math
import platform
import shutil
import sys
import tempfile
import traceback
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from llm_wiki_server.storage import lance  # noqa: E402

PROBE_PAGE_ID = "__lance_compat_probe__"
PROBE_CHUNKS = 3


# ── reporting ────────────────────────────────────────────────────────────


@dataclass
class Report:
    checks: list[tuple[str, bool, str]] = field(default_factory=list)

    def add(self, name: str, ok: bool, detail: str = "") -> bool:
        self.checks.append((name, ok, detail))
        mark = "PASS" if ok else "FAIL"
        line = f"[{mark}] {name}"
        if detail:
            line += f" — {detail}"
        print(line, flush=True)
        return ok

    def warn(self, name: str, detail: str = "") -> None:
        self.checks.append((name, True, f"WARN: {detail}"))
        print(f"[WARN] {name}" + (f" — {detail}" if detail else ""), flush=True)

    @property
    def failed(self) -> int:
        return sum(1 for _, ok, _ in self.checks if not ok)

    def verdict(self) -> int:
        print()
        if self.failed:
            print(f"VERDICT: INCOMPATIBLE — {self.failed}/{len(self.checks)} checks failed.")
            print("Next step: write a one-shot migration script before porting vectorstore.")
            return 1
        print(f"VERDICT: COMPATIBLE — all {len(self.checks)} checks passed.")
        print("Next step: port vectorstore.rs on top of llm_wiki_server/storage/lance.py.")
        return 0


def _versions() -> dict[str, Any]:
    info: dict[str, Any] = {
        "python": sys.version.split()[0],
        "platform": platform.platform(),
    }
    for module in ("lancedb", "lance", "pyarrow", "pylance"):
        try:
            mod = __import__(module)
            info[module] = getattr(mod, "__version__", "unknown")
        except Exception:  # noqa: BLE001 - diagnostics only
            info[module] = "not installed"
    return info


def _fake_embedding(seed: int, dim: int) -> list[float]:
    """Deterministic pseudo-embedding, same spirit as the Rust unit tests."""
    values = []
    for i in range(dim):
        x = ((seed * 2654435761) ^ i) & 0xFFFFFFFF
        values.append(math.sin(x / 0xFFFFFFFF))
    return values


# ── read-only checks ────────────────────────────────────────────────────


def check_dataset_shape(report: Report, db_path: Path) -> None:
    report.add("dataset directory exists", db_path.is_dir(), str(db_path))
    if not db_path.is_dir():
        return
    shape = json.loads(lance.lance_format_version(db_path))
    tables = shape.get("tables", {})
    report.add(
        "lance directory layout readable",
        bool(tables) or shape.get("exists", False),
        json.dumps(tables, ensure_ascii=False),
    )
    strays = lance.sqlite_sidecar_check(db_path).get("sqlite_files", [])
    if strays:
        report.warn("stray sqlite files next to dataset", ", ".join(strays))


def check_tables(report: Report, project: Path, db: Any) -> tuple[bool, int | None]:
    names = lance.list_tables(db)
    report.add(
        "connect + list tables",
        True,
        f"{len(names)} table(s): {', '.join(names) if names else '(none)'}",
    )
    has_v2 = lance.TABLE_V2 in names
    has_v1 = lance.TABLE_V1 in names
    if not (has_v2 or has_v1):
        report.warn(
            "no wiki vector table yet",
            "project never embedded — nothing to prove; re-run after an embed",
        )
        return False, None

    dim: int | None = None
    for name in (lance.TABLE_V2, lance.TABLE_V1):
        if name not in names:
            continue
        table = db.open_table(name)
        schema = table.schema
        width = lance.vector_dim(schema)
        rows = lance.table_row_count(table)
        report.add(
            f"open {lance.label(name)}",
            True,
            f"rows={rows}, vector_dim={width}",
        )
        if width is None:
            report.add(f"{name}: FixedSizeList 'vector' column", False, str(schema))
            continue
        expected = lance.chunk_schema(width) if name == lance.TABLE_V2 else lance.legacy_schema(width)
        actual_desc = lance.describe_schema(schema)
        drift = _schema_drift(expected, schema)
        report.add(
            f"{name}: schema matches Rust contract",
            not drift,
            "identical" if not drift else "; ".join(drift),
        )
        if name == lance.TABLE_V2:
            dim = width
            print("       schema:", json.dumps(actual_desc, ensure_ascii=False), flush=True)
    return has_v2, dim


def _schema_drift(expected: Any, actual: Any) -> list[str]:
    problems: list[str] = []
    exp_fields = list(expected)
    act_fields = list(actual)
    if len(exp_fields) != len(act_fields):
        problems.append(f"field count {len(act_fields)} != {len(exp_fields)}")
    for exp, act in zip(exp_fields, act_fields, strict=False):
        if exp.name != act.name:
            problems.append(f"column order: {act.name!r} != {exp.name!r}")
            continue
        if str(exp.type) != str(act.type):
            problems.append(f"{act.name}: type {act.type} != {exp.type}")
        if bool(exp.nullable) != bool(act.nullable):
            problems.append(f"{act.name}: nullable {act.nullable} != {exp.nullable}")
    return problems


def check_v2_rows(report: Report, project: Path, db: Any, dim: int | None, top_k: int = 5) -> None:
    if lance.TABLE_V2 not in lance.list_tables(db):
        return
    table = db.open_table(lance.TABLE_V2)
    rows = lance.read_all(table).to_pylist()
    report.add("read all v2 rows through pyarrow", True, f"{len(rows)} row(s)")
    if not rows:
        report.warn("v2 table is empty", "no rows to validate")
        return

    bad_ids = [
        r["chunk_id"]
        for r in rows[:2000]
        if r["chunk_id"] != f"{r['page_id']}#{r['chunk_index']}"
    ]
    report.add(
        "chunk_id == f'{page_id}#{chunk_index}'",
        not bad_ids,
        "ok" if not bad_ids else f"{len(bad_ids)} mismatch(es), e.g. {bad_ids[0]!r}",
    )

    pages = {r["page_id"] for r in rows}
    report.add("page_id column decodes", bool(pages), f"{len(pages)} distinct page(s)")

    unvalidatable = []
    for page_id in pages:
        try:
            lance.validate_page_id(page_id)
        except ValueError:
            unvalidatable.append(page_id)
    report.add(
        "page_id values pass the Rust filter-safety validator",
        not unvalidatable,
        "ok (incl. non-ASCII page ids)" if not unvalidatable else f"rejected: {unvalidatable[:3]}",
    )

    if dim:
        query = _fake_embedding(1, dim)
        try:
            hits = lance.search_chunks(project, query, top_k)
            report.add(
                "vector search executes",
                bool(hits),
                f"top score={hits[0]['score']:.4f}, page={hits[0]['page_id']!r}" if hits else "no hits",
            )
            ordered = all(
                hits[i]["score"] >= hits[i + 1]["score"] for i in range(len(hits) - 1)
            )
            report.add("search results sorted by score desc", ordered, f"{len(hits)} hit(s)")
            fields_ok = all(
                set(hit) == {"chunk_id", "page_id", "chunk_index", "chunk_text", "heading_path", "score"}
                for hit in hits
            )
            report.add("search rows expose the v2 result contract", fields_ok)
        except Exception as exc:  # noqa: BLE001 - the whole point is to surface it
            report.add("vector search executes", False, f"{type(exc).__name__}: {exc}")


# ── write checks (on the copy) ──────────────────────────────────────────


def check_write_roundtrip(report: Report, project: Path, dim: int) -> None:
    before_total = lance.count_chunks(project)

    chunks = [
        {
            "chunk_index": i,
            "chunk_text": f"{PROBE_PAGE_ID} chunk {i}",
            "heading_path": f"## Probe {i}",
            "embedding": _fake_embedding(i, dim),
        }
        for i in range(PROBE_CHUNKS)
    ]
    try:
        written = lance.upsert_chunks(project, PROBE_PAGE_ID, chunks)
        report.add("merge_insert upsert (new page)", written == PROBE_CHUNKS, f"{written} chunk(s)")
    except Exception as exc:  # noqa: BLE001
        report.add("merge_insert upsert (new page)", False, f"{type(exc).__name__}: {exc}")
        return

    after = lance.count_chunks(project)
    report.add(
        "row count grew by the probe size",
        after == before_total + PROBE_CHUNKS,
        f"{before_total} -> {after}",
    )

    try:
        written_table = lance.connect(project).open_table(lance.TABLE_V2)
        drift = _schema_drift(lance.chunk_schema(dim), written_table.schema)
        report.add(
            "table written by Python keeps the Rust schema",
            not drift,
            "identical" if not drift else "; ".join(drift),
        )
        dim_after = lance.vector_dim(written_table.schema)
        report.add("written vector dim matches", dim_after == dim, f"{dim} -> {dim_after}")
    except Exception as exc:  # noqa: BLE001
        report.add("table written by Python keeps the Rust schema", False, f"{type(exc).__name__}: {exc}")

    try:
        replacement = chunks[:1]
        lance.upsert_chunks(project, PROBE_PAGE_ID, replacement)
        replaced = lance.count_chunks(project)
        report.add(
            "page-scoped replace shrinks only that page",
            replaced == after - (PROBE_CHUNKS - 1),
            f"{after} -> {replaced}",
        )
    except Exception as exc:  # noqa: BLE001
        report.add("page-scoped replace", False, f"{type(exc).__name__}: {exc}")

    try:
        hits = lance.search_chunks(project, _fake_embedding(0, dim), 10)
        probe_hits = [h for h in hits if h["page_id"] == PROBE_PAGE_ID]
        report.add("probe chunks are searchable", bool(probe_hits), f"{len(probe_hits)} hit(s)")
    except Exception as exc:  # noqa: BLE001
        report.add("probe chunks are searchable", False, f"{type(exc).__name__}: {exc}")

    try:
        lance.delete_page(project, PROBE_PAGE_ID)
        final = lance.count_chunks(project)
        report.add(
            "delete_page removes the probe",
            final == before_total,
            f"{replaced} -> {final}",
        )
    except Exception as exc:  # noqa: BLE001
        report.add("delete_page removes the probe", False, f"{type(exc).__name__}: {exc}")


def check_revisions(report: Report, project: Path) -> None:
    directory = project / lance.STATE_DIR / lance.REVISION_DIR
    if not directory.is_dir():
        report.warn("embedding revision sidecars", "directory absent (never embedded here)")
        return
    files = sorted(directory.glob("*.revision"))
    unreadable = [p.name for p in files if not p.read_text(encoding="utf-8", errors="replace").strip()]
    report.add(
        "embedding revision sidecars readable",
        not unreadable,
        f"{len(files)} file(s)" + (f", {len(unreadable)} empty" if unreadable else ""),
    )


def check_legacy(report: Report, project: Path, db: Any) -> None:
    names = lance.list_tables(db)
    if lance.TABLE_V1 not in names:
        report.warn("legacy v1 table absent", "expected for projects re-indexed to v2")
        return
    count = lance.legacy_row_count(project)
    width = lance.vector_dim(db.open_table(lance.TABLE_V1).schema)
    report.add("legacy v1 table opens", True, f"rows={count}, vector_dim={width}")
    if count and width:
        try:
            hits = lance.legacy_search(project, _fake_embedding(0, width), 3)
            report.add("legacy v1 search executes", bool(hits), f"{len(hits)} hit(s)")
        except Exception as exc:  # noqa: BLE001
            report.add("legacy v1 search executes", False, f"{type(exc).__name__}: {exc}")


def check_optimize(report: Report, project: Path) -> None:
    try:
        lance.optimize_chunks(project)
        report.add("optimize (compact + prune) is non-fatal", True)
    except Exception as exc:  # noqa: BLE001
        report.add("optimize (compact + prune) is non-fatal", False, f"{type(exc).__name__}: {exc}")


# ── entry point ─────────────────────────────────────────────────────────


def resolve_paths(args: argparse.Namespace) -> tuple[Path, Path]:
    """Return (project_root, dataset_dir)."""
    if args.db:
        dataset = Path(args.db).expanduser().resolve()
        project = dataset.parent.parent
        return project, dataset
    project = Path(args.project).expanduser().resolve()
    return project, Path(lance.db_uri(project))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Verify Python can read/write a Lance dataset written by the Rust server.",
    )
    parser.add_argument("project", nargs="?", help="project root (contains .llm-wiki/)")
    parser.add_argument("--db", help="lancedb directory, overrides the project lookup")
    parser.add_argument(
        "--in-place",
        action="store_true",
        help="run write checks against the real dataset instead of a temp copy",
    )
    parser.add_argument(
        "--keep-copy",
        action="store_true",
        help="keep the temp copy after the run (path is printed)",
    )
    parser.add_argument(
        "--skip-write",
        action="store_true",
        help="read-only mode: skip upsert/delete/optimize checks",
    )
    parser.add_argument(
        "--dim",
        type=int,
        help="embedding dim to use when no table exists yet (needed for a write test)",
    )
    args = parser.parse_args(argv)

    if not args.project and not args.db:
        parser.error("pass a project root or --db")

    project, dataset = resolve_paths(args)
    print("LLM Wiki — Lance format compatibility check (§4.1)")
    print("versions:", json.dumps(_versions(), ensure_ascii=False))
    print(f"project: {project}")
    print(f"dataset: {dataset}")
    print()

    report = Report()
    if not dataset.is_dir():
        report.add("dataset directory exists", False, f"{dataset} not found")
        return report.verdict()

    work_root: Path | None = None
    work_project = project
    work_dataset = dataset
    if not args.in_place:
        work_root = Path(tempfile.mkdtemp(prefix="llm-wiki-lance-compat-"))
        work_dataset = work_root / lance.STATE_DIR / lance.LANCE_DIR
        work_dataset.parent.mkdir(parents=True, exist_ok=True)
        shutil.copytree(dataset, work_dataset)
        work_project = work_root
        revisions = project / lance.STATE_DIR / lance.REVISION_DIR
        if revisions.is_dir():
            shutil.copytree(revisions, work_root / lance.STATE_DIR / lance.REVISION_DIR)
        print(f"write checks run on a copy: {work_dataset}\n")

    try:
        check_dataset_shape(report, work_dataset)
        db = lance.connect(work_project)
        has_v2, dim = check_tables(report, work_project, db)

        dim = args.dim or dim
        if has_v2 and dim:
            check_v2_rows(report, work_project, db, dim)
        check_legacy(report, work_project, db)
        check_revisions(report, work_project)

        if args.skip_write:
            report.warn("write checks", "skipped by --skip-write")
        elif dim is None:
            report.warn(
                "write checks",
                "no vector table and no --dim given; re-run with --dim <n> to test writes",
            )
        else:
            check_write_roundtrip(report, work_project, dim)
            check_optimize(report, work_project)
    except Exception:  # noqa: BLE001 - fail loudly with the real traceback
        report.add("run completed without unexpected exception", False, traceback.format_exc(limit=6))
    finally:
        if work_root is not None:
            if args.keep_copy:
                print(f"\ntemp copy kept at: {work_root}")
            else:
                shutil.rmtree(work_root, ignore_errors=True)

    return report.verdict()


if __name__ == "__main__":
    raise SystemExit(main())
