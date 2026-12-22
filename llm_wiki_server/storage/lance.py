"""LanceDB adapter — Python mirror of ``src-tauri/src/commands/vectorstore.rs``.

This is the §4.1 risk surface of the migration: the Rust side writes these
tables with the ``lancedb 0.27`` crate, the Python side reads them with
``lancedb>=0.30`` + ``pylance``. Everything here is therefore written as a
*contract* mirror, not as a new design:

* table names, column names, nullability and the FixedSizeList vector layout
  match the Rust schema exactly;
* the score formula is ``1 / (1 + _distance)`` for both v1 and v2;
* chunk upsert is a ``merge_insert`` on ``chunk_id`` with
  ``when_not_matched_by_source_delete("page_id = '...'")``, i.e. atomic
  page-scoped replacement, and an empty chunk list is a no-op;
* page ids are validated against the same character blocklist so we never
  interpolate quotes/backslashes/control/format characters into a filter.

The SDK is synchronous. Callers on the event loop should wrap calls with
``asyncio.to_thread(...)``; the functions stay sync so they can also be used
from CLI tools and the compatibility verifier.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
from collections.abc import Iterable, Sequence
from pathlib import Path
from typing import Any

import pyarrow as pa

from ..ingest_leases import project_mutation

# ── constants mirrored from vectorstore.rs ────────────────────────────────

#: Legacy per-page table (one row per page).
TABLE_V1 = "wiki_vectors"
#: Current per-chunk table (many rows per page).
TABLE_V2 = "wiki_chunks_v2"
#: ``{project}/.llm-wiki`` — all app state lives under this directory.
STATE_DIR = ".llm-wiki"
#: ``{project}/.llm-wiki/lancedb`` — the LanceDB database directory.
LANCE_DIR = "lancedb"
#: ``{project}/.llm-wiki/embedding-revisions`` — per-page fingerprint sidecars.
REVISION_DIR = "embedding-revisions"
MAX_PAGE_ID_CHARS = 256

#: Lance storage format we *write* with. Pinned for the dual-track window: the
#: Rust server links the ``lance`` crate bundled in the ``lancedb 0.27`` crate,
#: whose reader panics on the format the current SDK writes by default (2.2).
#: ``2.0`` is readable by both sides — verified against lancedb-python 0.27.1,
#: the closest proxy for the crate. Do not bump until Rust is gone.
DATA_STORAGE_VERSION = "2.0"

#: Characters rejected by the Rust validator (control chars are checked
#: separately). Kept as explicit code-point ranges so the Python side rejects
#: exactly the same ids.
_DISALLOWED_SINGLE = frozenset({"\\", "'", '"', "\u00ad", "\u061c", "\ufeff"})
_DISALLOWED_RANGES: tuple[tuple[int, int], ...] = (
    (0x200B, 0x200F),
    (0x2028, 0x202E),
    (0x2060, 0x206F),
    (0xFFF9, 0xFFFB),
    (0xE0000, 0xE007F),
)


class LanceCompatError(RuntimeError):
    """Raised when the on-disk Lance data does not match the expected contract."""


# ── paths ────────────────────────────────────────────────────────────────


def db_uri(project_path: str | os.PathLike[str]) -> str:
    """Return the LanceDB URI for a project, matching ``vectorstore.rs::db_path``."""
    root = Path(project_path)
    return str(root / STATE_DIR / LANCE_DIR).replace("\\", "/")


def revision_path(project_path: str | os.PathLike[str], page_id: str) -> Path:
    """``{project}/.llm-wiki/embedding-revisions/{sha256(page_id)}.revision``."""
    digest = hashlib.sha256(page_id.encode("utf-8")).hexdigest()
    return Path(project_path) / STATE_DIR / REVISION_DIR / f"{digest}.revision"


def label(table: str) -> str:
    """Human-readable table label used in reports."""
    if table == TABLE_V1:
        return f"{TABLE_V1} (v1, legacy, one row per page)"
    if table == TABLE_V2:
        return f"{TABLE_V2} (v2, one row per chunk)"
    return table


# ── page id validation ───────────────────────────────────────────────────


def _is_disallowed(cp: int) -> bool:
    if cp < 0x20 or cp == 0x7F:  # C0 controls + DEL
        return True
    if cp in _DISALLOWED_SINGLE:
        return True
    if 0x80 <= cp <= 0x9F:  # C1 controls
        return True
    return any(lo <= cp <= hi for lo, hi in _DISALLOWED_RANGES)


def validate_page_id(page_id: str) -> None:
    """Raise :class:`ValueError` if ``page_id`` is unsafe for a Lance filter.

    Mirrors ``validate_page_id_common``: non-empty, at most
    ``MAX_PAGE_ID_CHARS`` characters, no quotes/backslashes/control/format
    characters. Unicode wiki stems (CJK, ``·``, ``：``, ``（）``, spaces,
    ``#``, ``/``) stay valid.
    """
    if not page_id or len(page_id) > MAX_PAGE_ID_CHARS:
        raise ValueError("Invalid page_id: empty or too long")
    for ch in page_id:
        if _is_disallowed(ord(ch)):
            raise ValueError(
                f"Invalid page_id: contains disallowed character {ch!r}: {page_id}"
            )


def page_id_filter(page_id: str) -> str:
    """Build the ``page_id = '...'`` predicate (validated, so no escaping needed)."""
    validate_page_id(page_id)
    return f"page_id = '{page_id}'"


# ── connection helpers ───────────────────────────────────────────────────


def connect(project_path: str | os.PathLike[str]) -> Any:
    """Open the project's LanceDB database (creates the directory if missing)."""
    import lancedb

    uri = db_uri(project_path)
    Path(uri).parent.mkdir(parents=True, exist_ok=True)
    return lancedb.connect(uri)


def list_tables(db: Any) -> list[str]:
    """Return table names across lancedb SDK versions.

    ``table_names()`` returned a plain ``list`` up to ~0.20 and a
    ``ListTablesResponse``-like object afterwards; ``list_tables()`` is the
    forward-looking name. Accept all three shapes.
    """
    for attr in ("list_tables", "table_names"):
        fn = getattr(db, attr, None)
        if fn is None:
            continue
        try:
            result = fn()
        except TypeError:
            continue
        if isinstance(result, list):
            return [str(name) for name in result]
        names = getattr(result, "tables", None)
        if names is not None:
            return [str(name) for name in names]
        if isinstance(result, Iterable) and not isinstance(result, (str, bytes)):
            return [str(name) for name in result]
    raise LanceCompatError("lancedb connection exposes neither list_tables() nor table_names()")


def table_row_count(table: Any, predicate: str | None = None) -> int:
    """``count_rows`` with and without a filter, tolerating old signatures."""
    try:
        return int(table.count_rows(predicate))
    except TypeError:
        return int(table.count_rows())


def read_all(table: Any) -> pa.Table:
    """Load a whole table as Arrow (used by the compatibility report)."""
    to_arrow = getattr(table, "to_arrow", None)
    if to_arrow is not None:
        return to_arrow()
    return table.to_lance().to_table()


def drop_table(db: Any, name: str) -> None:
    """Drop a table; lancedb 0.27-era bindings took an extra namespace arg."""
    try:
        db.drop_table(name)
    except TypeError:
        db.drop_table(name, [])


def create_table(db: Any, name: str, data: Any) -> Any:
    """Create a table pinned to :data:`DATA_STORAGE_VERSION`.

    Pinning matters only at creation time — later appends and merges keep the
    table's storage version — so every table this module creates stays readable
    by the Rust server during the dual-track period. Falls back to the SDK
    default on builders that don't accept the keyword.
    """
    try:
        return db.create_table(name, data, data_storage_version=DATA_STORAGE_VERSION)
    except TypeError:
        return db.create_table(name, data)


# ── schema construction ─────────────────────────────────────────────────


def _vector_type(dim: int) -> pa.DataType:
    return pa.list_(pa.field("item", pa.float32(), nullable=True), dim)


def chunk_schema(dim: int) -> pa.Schema:
    """v2 chunk schema, byte-for-byte the Rust ``make_schema_v2`` layout."""
    if dim <= 0:
        raise ValueError("embedding dim must be positive")
    return pa.schema(
        [
            pa.field("chunk_id", pa.utf8(), nullable=False),
            pa.field("page_id", pa.utf8(), nullable=False),
            pa.field("chunk_index", pa.uint32(), nullable=False),
            pa.field("chunk_text", pa.utf8(), nullable=False),
            pa.field("heading_path", pa.utf8(), nullable=False),
            pa.field("vector", _vector_type(dim), nullable=False),
        ]
    )


def legacy_schema(dim: int) -> pa.Schema:
    """v1 page schema, mirroring ``make_schema``."""
    if dim <= 0:
        raise ValueError("embedding dim must be positive")
    return pa.schema(
        [
            pa.field("page_id", pa.utf8(), nullable=False),
            pa.field("vector", _vector_type(dim), nullable=False),
        ]
    )


def _fixed_list(values: Sequence[Sequence[float]], dim: int) -> pa.FixedSizeListArray:
    flat = pa.array([float(x) for vec in values for x in vec], type=pa.float32())
    return pa.FixedSizeListArray.from_arrays(flat, list_size=dim)


def chunks_to_arrow(page_id: str, chunks: Sequence[dict[str, Any]], dim: int) -> pa.Table:
    """Build the v2 Arrow batch exactly as ``make_batch_v2`` does.

    ``chunk_id`` is always derived as ``f"{page_id}#{chunk_index}"`` — a
    client-supplied id is never trusted, same as the Rust side.
    """
    validate_page_id(page_id)
    for chunk in chunks:
        emb = chunk["embedding"]
        if len(emb) != dim:
            raise ValueError(
                f"Chunk #{chunk['chunk_index']} has embedding dim {len(emb)} "
                f"but batch dim is {dim}"
            )
    columns = {
        "chunk_id": [f"{page_id}#{int(c['chunk_index'])}" for c in chunks],
        "page_id": [page_id] * len(chunks),
        "chunk_index": [int(c["chunk_index"]) for c in chunks],
        "chunk_text": [str(c["chunk_text"]) for c in chunks],
        "heading_path": [str(c.get("heading_path", "")) for c in chunks],
    }
    arrays = [
        pa.array(columns["chunk_id"], type=pa.utf8()),
        pa.array(columns["page_id"], type=pa.utf8()),
        pa.array(columns["chunk_index"], type=pa.uint32()),
        pa.array(columns["chunk_text"], type=pa.utf8()),
        pa.array(columns["heading_path"], type=pa.utf8()),
        _fixed_list([c["embedding"] for c in chunks], dim),
    ]
    return pa.Table.from_arrays(arrays, schema=chunk_schema(dim))


# ── v2 chunk store ──────────────────────────────────────────────────────


@project_mutation
def upsert_chunks(
    project_path: str | os.PathLike[str],
    page_id: str,
    chunks: Sequence[dict[str, Any]],
) -> int:
    """Atomically replace every chunk of ``page_id``.

    Mirrors ``vector_upsert_chunks``: an empty ``chunks`` sequence is a no-op
    (transient ingest failures must not wipe a good index), and rows of other
    pages are untouched by ``when_not_matched_by_source_delete``.

    Returns the number of chunks written.
    """
    validate_page_id(page_id)
    if not chunks:
        return 0

    dim = len(chunks[0]["embedding"])
    if dim == 0:
        raise ValueError("Chunk #0 has empty embedding")

    data = chunks_to_arrow(page_id, chunks, dim)
    db = connect(project_path)
    if TABLE_V2 in list_tables(db):
        table = db.open_table(TABLE_V2)
        (
            table.merge_insert(["chunk_id"])
            .when_matched_update_all()
            .when_not_matched_insert_all()
            .when_not_matched_by_source_delete(page_id_filter(page_id))
            .execute(data)
        )
    else:
        create_table(db, TABLE_V2, data)
    return len(chunks)


def search_chunks(
    project_path: str | os.PathLike[str],
    query_embedding: Sequence[float],
    top_k: int,
) -> list[dict[str, Any]]:
    """Top-K chunks with ``score = 1 / (1 + _distance)`` (v1 convention kept)."""
    db = connect(project_path)
    if TABLE_V2 not in list_tables(db):
        return []
    table = db.open_table(TABLE_V2)
    rows = table.search(list(query_embedding), vector_column_name="vector").limit(top_k).to_list()
    return [
        {
            "chunk_id": row["chunk_id"],
            "page_id": row["page_id"],
            "chunk_index": int(row["chunk_index"]),
            "chunk_text": row["chunk_text"],
            "heading_path": row["heading_path"],
            "score": 1.0 / (1.0 + float(row["_distance"])),
        }
        for row in rows
    ]


@project_mutation
def delete_page(project_path: str | os.PathLike[str], page_id: str) -> None:
    """Delete all chunks of a page. Idempotent: a missing table is a no-op."""
    validate_page_id(page_id)
    db = connect(project_path)
    if TABLE_V2 not in list_tables(db):
        return
    db.open_table(TABLE_V2).delete(page_id_filter(page_id))


def count_chunks(project_path: str | os.PathLike[str]) -> int:
    """Total v2 row count (chunks, not pages)."""
    db = connect(project_path)
    if TABLE_V2 not in list_tables(db):
        return 0
    return table_row_count(db.open_table(TABLE_V2))


@project_mutation
def clear_chunks(project_path: str | os.PathLike[str]) -> None:
    """Drop the whole v2 table (Settings → Embedding → re-index all pages)."""
    db = connect(project_path)
    if TABLE_V2 not in list_tables(db):
        remove_config_fingerprint(project_path)
        return
    drop_table(db, TABLE_V2)
    remove_config_fingerprint(project_path)


@project_mutation
def optimize_chunks(project_path: str | os.PathLike[str]) -> None:
    """Compact + prune old versions, best effort.

    Equivalent to the Rust ``OptimizeAction::Compact`` followed by
    ``OptimizeAction::Prune{delete_unverified:false}``. Never raises: a failed
    maintenance pass must not fail an already-successful rebuild.
    """
    db = connect(project_path)
    if TABLE_V2 not in list_tables(db):
        return
    table = db.open_table(TABLE_V2)
    try:
        table.optimize()  # lancedb >= 0.10: compact + prune in one call
        return
    except AttributeError:
        pass
    except Exception:  # noqa: BLE001 - maintenance is advisory
        return
    for name in ("compact_files", "cleanup_old_versions"):
        fn = getattr(table, name, None)
        if fn is None:
            continue
        with contextlib.suppress(Exception):  # maintenance is advisory
            fn()


# ── v1 legacy table ────────────────────────────────────────────────────


def legacy_row_count(project_path: str | os.PathLike[str]) -> int:
    """Row count of the legacy per-page table (0 when absent or empty)."""
    db = connect(project_path)
    if TABLE_V1 not in list_tables(db):
        return 0
    return table_row_count(db.open_table(TABLE_V1))


@project_mutation
def legacy_upsert(
    project_path: str | os.PathLike[str],
    page_id: str,
    embedding: Sequence[float],
) -> None:
    """Write one legacy page vector (kept for dual-track verification only)."""
    validate_page_id(page_id)
    dim = len(embedding)
    if dim == 0:
        raise ValueError("empty embedding")
    data = pa.Table.from_arrays(
        [
            pa.array([page_id], type=pa.utf8()),
            _fixed_list([embedding], dim),
        ],
        schema=legacy_schema(dim),
    )
    db = connect(project_path)
    if TABLE_V1 in list_tables(db):
        table = db.open_table(TABLE_V1)
        table.delete(page_id_filter(page_id))
        table.add(data)
    else:
        create_table(db, TABLE_V1, data)


def legacy_search(
    project_path: str | os.PathLike[str],
    query_embedding: Sequence[float],
    top_k: int,
) -> list[dict[str, Any]]:
    """v1 search: ``[{page_id, score}]`` with the same score formula."""
    db = connect(project_path)
    if TABLE_V1 not in list_tables(db):
        return []
    rows = (
        db.open_table(TABLE_V1)
        .search(list(query_embedding), vector_column_name="vector")
        .limit(top_k)
        .to_list()
    )
    return [
        {"page_id": row["page_id"], "score": 1.0 / (1.0 + float(row["_distance"]))}
        for row in rows
    ]


@project_mutation
def drop_legacy(project_path: str | os.PathLike[str]) -> None:
    """Drop the legacy table after a v2 re-index. No-op when absent."""
    db = connect(project_path)
    if TABLE_V1 not in list_tables(db):
        return
    drop_table(db, TABLE_V1)


# ── embedding revision sidecars ─────────────────────────────────────────


def load_revision(project_path: str | os.PathLike[str], page_id: str) -> str | None:
    """Read the stored embedding fingerprint, or ``None`` when missing/empty."""
    try:
        value = revision_path(project_path, page_id).read_text(encoding="utf-8").strip()
    except OSError:
        return None
    return value or None


@project_mutation
def save_revision(project_path: str | os.PathLike[str], page_id: str, fingerprint: str) -> None:
    """Atomically write the fingerprint (temp file + ``os.replace``)."""
    path = revision_path(project_path, page_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(f".tmp-{os.getpid()}")
    tmp.write_text(fingerprint, encoding="utf-8")
    os.replace(tmp, path)


@project_mutation
def invalidate_page_revision(project_path: str | os.PathLike[str], page_id: str) -> None:
    """Remove the fingerprint sidecar; missing file is fine."""
    with contextlib.suppress(FileNotFoundError):
        revision_path(project_path, page_id).unlink()


# ── embedding config fingerprint sidecar ─────────────────────────────────

#: ``{project}/.llm-wiki/embedding-config-fingerprint`` — settings-only hash of
#: the embedding config that produced the current chunk table. Written after
#: each successful embed; ``vector_index_stale`` compares it against the live
#: config so the "配置已变更，向量库待重建" warning survives app restarts.
CONFIG_FINGERPRINT_FILENAME = "embedding-config-fingerprint"


def config_fingerprint_path(project_path: str | os.PathLike[str]) -> Path:
    return Path(project_path) / STATE_DIR / CONFIG_FINGERPRINT_FILENAME


def load_config_fingerprint(project_path: str | os.PathLike[str]) -> str | None:
    """Read the stored config fingerprint, or ``None`` when missing/empty."""
    try:
        value = config_fingerprint_path(project_path).read_text(encoding="utf-8").strip()
    except OSError:
        return None
    return value or None


@project_mutation
def save_config_fingerprint(project_path: str | os.PathLike[str], fingerprint: str) -> None:
    """Atomically write the config fingerprint (temp file + ``os.replace``)."""
    path = config_fingerprint_path(project_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(f".tmp-{os.getpid()}")
    tmp.write_text(fingerprint, encoding="utf-8")
    os.replace(tmp, path)


@project_mutation
def remove_config_fingerprint(project_path: str | os.PathLike[str]) -> None:
    """Drop the config fingerprint sidecar; missing file is fine."""
    with contextlib.suppress(FileNotFoundError):
        config_fingerprint_path(project_path).unlink()


# ── diagnostics used by scripts/verify_lance_compat.py ──────────────────


def describe_schema(schema: pa.Schema) -> list[dict[str, Any]]:
    """JSON-friendly schema dump (type repr + vector dim + nullability)."""
    out: list[dict[str, Any]] = []
    for field in schema:
        entry: dict[str, Any] = {
            "name": field.name,
            "type": str(field.type),
            "nullable": bool(field.nullable),
        }
        if pa.types.is_fixed_size_list(field.type):
            entry["list_size"] = field.type.list_size
            entry["value_type"] = str(field.type.value_type)
        out.append(entry)
    return out


def vector_dim(schema: pa.Schema, column: str = "vector") -> int | None:
    """FixedSizeList width of the ``vector`` column, or ``None`` when absent."""
    for field in schema:
        if field.name == column and pa.types.is_fixed_size_list(field.type):
            return int(field.type.list_size)
    return None


def lance_format_version(db_path: str | os.PathLike[str]) -> str:
    """Best-effort Lance manifest version probe.

    Lance stores the format version in the ``lance-format-lance-*`` /
    ``_versions/*.manifest`` metadata; rather than parse protobuf manifests we
    report the directory shape, which is enough to spot an incompatible
    layout bump during the migration.
    """
    path = Path(db_path)
    tables: dict[str, Any] = {}
    if not path.exists():
        return json.dumps({"exists": False})
    for child in sorted(path.iterdir()):
        if not child.is_dir() or not child.name.endswith(".lance"):
            continue
        versions = child / "_versions"
        entries = sorted(p.name for p in versions.iterdir()) if versions.is_dir() else []
        tables[child.name] = {
            "versions": len(entries),
            "latest_manifest": entries[-1] if entries else None,
            "has_data_dir": (child / "data").is_dir(),
        }
    return json.dumps({"exists": True, "tables": tables}, ensure_ascii=False)


def sqlite_sidecar_check(db_path: str | os.PathLike[str]) -> dict[str, Any]:
    """Sanity check that no stray SQLite index files accompany the dataset."""
    path = Path(db_path)
    found = [p.name for p in path.rglob("*.sqlite")] if path.exists() else []
    return {"sqlite_files": found}
