"""Contract tests for project maintenance (rebuild index / archive round-trip).

Mirrors the Rust tests in the removed ``project_maintenance.rs`` so the
on-disk behavior stays interchangeable between the two backends.
"""

from __future__ import annotations

import io
import zipfile
from pathlib import Path

import pytest
from llm_wiki_server.commands import project_maintenance as pm


def _make_project(root: Path) -> None:
    (root / "wiki/entities").mkdir(parents=True)
    (root / "wiki/concepts").mkdir(parents=True)
    (root / "wiki/.llm-wiki").mkdir(parents=True)
    (root / "wiki/entities/a.md").write_text(
        "---\ntype: entity\ntitle: Alpha\n---\nBody", encoding="utf-8"
    )
    (root / "wiki/concepts/a.md").write_text(
        "---\ntype: concept\ntitle: Also Alpha\n---\nBody", encoding="utf-8"
    )
    (root / "wiki/index.md").write_text("# old index", encoding="utf-8")
    (root / "wiki/overview.md").write_text("---\ntype: other\ntitle: O\n---", encoding="utf-8")
    (root / "wiki/.llm-wiki/ingest-cache.json").write_text("{}", encoding="utf-8")


def test_rebuild_writes_grouped_index(tmp_path: Path) -> None:
    project = tmp_path / "proj"
    _make_project(project)

    result = pm.rebuild_wiki_index(str(project))

    assert result.pages == 2  # overview.md is skipped by stem
    assert result.groups == 2
    index = (project / "wiki/index.md").read_text(encoding="utf-8")
    assert "## entity" in index
    assert "[[entities/a|Alpha]]" in index
    assert "[[concepts/a|Also Alpha]]" in index
    assert "overview" not in index.lower() or "# Wiki Index" in index
    # Atomic write leaves no temporary file behind.
    assert not (project / "wiki/.index.md.rebuild.tmp").exists()


def test_rebuild_missing_wiki_raises(tmp_path: Path) -> None:
    with pytest.raises(FileNotFoundError):
        pm.rebuild_wiki_index(str(tmp_path))


def test_export_import_round_trip_preserves_hidden_state(tmp_path: Path) -> None:
    source = tmp_path / "source"
    target_parent = tmp_path / "imports"
    target_parent.mkdir()
    _make_project(source)

    buffer = io.BytesIO()
    pm.export_project_archive(str(source), buffer)
    buffer.seek(0)

    imported = pm.import_project_archive(buffer, str(target_parent), "restored")
    imported_path = Path(imported)

    assert imported_path == target_parent / "restored"
    assert (imported_path / "wiki/index.md").read_text(encoding="utf-8") == "# old index"
    assert (
        imported_path / "wiki/.llm-wiki/ingest-cache.json"
    ).read_text(encoding="utf-8") == "{}"
    assert not (imported_path / "wiki/entities/a.md").is_symlink()


def test_export_to_disk_uses_timestamp_and_never_overwrites(tmp_path: Path) -> None:
    source = tmp_path / "proj"
    _make_project(source)
    export_dir = tmp_path / "export"

    first = pm.export_project_to_disk(str(source), export_dir, "demo")
    second = pm.export_project_to_disk(str(source), export_dir, "demo")

    assert export_dir.is_dir()
    first_path = Path(first["path"])
    second_path = Path(second["path"])
    assert first_path.parent == export_dir
    assert second_path.parent == export_dir
    assert first_path != second_path  # same-second collision gets a -2 suffix
    assert first["directory"] == str(export_dir)
    assert first_path.is_file() and second_path.is_file()
    assert first["filename"].endswith(".llmwiki.zip")
    with zipfile.ZipFile(first_path) as archive:
        names = archive.namelist()
    assert "wiki/index.md" in names
    assert "wiki/.llm-wiki/ingest-cache.json" in names  # hidden state preserved


def test_export_to_disk_sanitizes_name(tmp_path: Path) -> None:
    source = tmp_path / "proj"
    _make_project(source)
    result = pm.export_project_to_disk(str(source), tmp_path / "export", 'a/b:c*?"<>|')
    filename = result["filename"]
    assert Path(result["path"]).is_file()
    assert filename.startswith("a_b_c")
    assert not set('/\\:<>"|?*') & set(filename)  # no Windows-illegal characters


def test_export_to_disk_missing_project_raises(tmp_path: Path) -> None:
    with pytest.raises(FileNotFoundError):
        pm.export_project_to_disk(str(tmp_path / "missing"), tmp_path / "export", "demo")
    # No half-written archive is left behind for a missing project.
    assert list((tmp_path / "export").glob("*.zip")) == []


def test_export_to_disk_prefixes_windows_reserved_names(tmp_path: Path) -> None:
    source = tmp_path / "proj"
    _make_project(source)
    export_dir = tmp_path / "export"
    for name in ("CON", "prn", "AUX", "Nul", "com1", "LPT4"):
        result = pm.export_project_to_disk(str(source), export_dir, name)
        filename = result["filename"]
        assert Path(result["path"]).is_file()
        assert filename.startswith("_"), f"{name!r} not prefixed: {filename!r}"
        Path(result["path"]).unlink()
    # Non-reserved names keep their stem untouched.
    ok = pm.export_project_to_disk(str(source), export_dir, "console")
    assert ok["filename"].startswith("console.")


def test_export_to_disk_truncates_long_names(tmp_path: Path) -> None:
    source = tmp_path / "proj"
    _make_project(source)
    result = pm.export_project_to_disk(str(source), tmp_path / "export", "w" * 300)
    # Stem capped at 100 chars: <100w>.<15-char timestamp>.llmwiki.zip
    assert result["filename"].startswith("w" * 100 + ".")
    assert not result["filename"].startswith("w" * 101)
    assert Path(result["path"]).is_file()


def test_export_skips_symlinks(tmp_path: Path) -> None:
    source = tmp_path / "proj"
    (source / "wiki").mkdir(parents=True)
    (source / "wiki/index.md").write_text("# Index", encoding="utf-8")
    outside = tmp_path / "outside.txt"
    outside.write_text("secret", encoding="utf-8")
    link = source / "wiki/link.md"
    try:
        link.symlink_to(outside)
    except OSError:
        pytest.skip("symlink unsupported on this platform/filesystem")

    buffer = io.BytesIO()
    pm.export_project_archive(str(source), buffer)
    buffer.seek(0)

    names = zipfile.ZipFile(buffer).namelist()
    assert "wiki/index.md" in names
    assert "wiki/link.md" not in names


def test_import_rejects_missing_index_marker(tmp_path: Path) -> None:
    parent = tmp_path / "imports"
    parent.mkdir()
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("wiki/other.md", "not the marker")
    buffer.seek(0)

    with pytest.raises(ValueError, match="wiki/index.md is missing"):
        pm.import_project_archive(buffer, str(parent), "bad")


def test_import_rejects_path_traversal(tmp_path: Path) -> None:
    parent = tmp_path / "imports"
    parent.mkdir()
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("wiki/index.md", "# Index")
        archive.writestr("../escape.md", "boom")
    buffer.seek(0)

    with pytest.raises(ValueError, match="Unsafe archive path"):
        pm.import_project_archive(buffer, str(parent), "evil")


def test_import_rejects_non_empty_target(tmp_path: Path) -> None:
    parent = tmp_path / "imports"
    target = parent / "dup"
    target.mkdir(parents=True)
    (target / "existing.txt").write_text("x", encoding="utf-8")

    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("wiki/index.md", "# Index")
    buffer.seek(0)

    with pytest.raises(FileExistsError):
        pm.import_project_archive(buffer, str(parent), "dup")


def test_import_rejects_unsafe_name(tmp_path: Path) -> None:
    parent = tmp_path / "imports"
    parent.mkdir()
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("wiki/index.md", "# Index")
    buffer.seek(0)

    for bad in ("../escape", "a/b", "", ".."):
        with pytest.raises(ValueError):
            pm.import_project_archive(buffer, str(parent), bad)
