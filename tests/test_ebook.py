"""EPUB extraction tests using a minimal in-memory book built with ``zipfile``.

No binary fixtures are stored in the repository: each test writes a tiny EPUB
(a mimetype entry, ``META-INF/container.xml``, an OPF package, an NCX and one
XHTML chapter) into ``tmp_path``.
"""

from __future__ import annotations

import zipfile
from pathlib import Path

import pytest
from llm_wiki_server.commands import ebook

_CHAPTER_XHTML = """<?xml version="1.0" encoding="UTF-8"?>
<html xmlns="http://www.w3.org/1999/xhtml">
  <head><title>Chapter One</title></head>
  <body>
    <h1>Chapter One</h1>
    <p>Hello <strong>EPUB</strong> world.</p>
    <ul><li>First item</li><li>Second item</li></ul>
    <p><a href="https://example.com">Example</a></p>
    <p><img src="diagram.png" alt="Diagram" /></p>
    <script>alert('hidden')</script>
  </body>
</html>
"""


def _build_epub(
    path: Path,
    *,
    chapters: dict[str, bytes] | None = None,
    title: str = "Test Book",
    author: str = "Ada Lovelace",
) -> Path:
    chapter_files = chapters if chapters is not None else {"chapter1.xhtml": _CHAPTER_XHTML.encode()}
    manifest_items = [
        '<item id="ncx" href="toc.ncx" media-type="application/x-dtbncx+xml"/>'
    ]
    spine_items: list[str] = []
    for index, name in enumerate(chapter_files, start=1):
        item_id = f"ch{index}"
        manifest_items.append(
            f'<item id="{item_id}" href="{name}" media-type="application/xhtml+xml"/>'
        )
        spine_items.append(f'<itemref idref="{item_id}"/>')

    nav_points = "".join(
        f'<navPoint id="n{index}" playOrder="{index}">'
        f"<navLabel><text>Chapter {index}</text></navLabel>"
        f'<content src="{name}"/>'
        "</navPoint>"
        for index, name in enumerate(chapter_files, start=1)
    )
    opf = f"""<?xml version="1.0" encoding="UTF-8"?>
<package xmlns="http://www.idpf.org/2007/opf" unique-identifier="bookid" version="2.0">
  <metadata xmlns:dc="http://purl.org/dc/elements/1.1/">
    <dc:title>{title}</dc:title>
    <dc:creator>{author}</dc:creator>
    <dc:language>en</dc:language>
    <dc:identifier id="bookid">urn:uuid:test-book</dc:identifier>
  </metadata>
  <manifest>
    {''.join(manifest_items)}
  </manifest>
  <spine toc="ncx">
    {''.join(spine_items)}
  </spine>
</package>
"""
    container = """<?xml version="1.0" encoding="UTF-8"?>
<container version="1.0" xmlns="urn:oasis:names:tc:opendocument:xmlns:container">
  <rootfiles>
    <rootfile full-path="OEBPS/content.opf" media-type="application/oebps-package+xml"/>
  </rootfiles>
</container>
"""
    ncx = f"""<?xml version="1.0" encoding="UTF-8"?>
<ncx xmlns="http://www.daisy.org/z3986/2005/ncx/" version="2005-1">
  <head><meta name="dtb:uid" content="urn:uuid:test-book"/></head>
  <docTitle><text>{title}</text></docTitle>
  <navMap>{nav_points}</navMap>
</ncx>
"""
    with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("mimetype", "application/epub+zip", compress_type=zipfile.ZIP_STORED)
        archive.writestr("META-INF/container.xml", container)
        archive.writestr("OEBPS/content.opf", opf)
        archive.writestr("OEBPS/toc.ncx", ncx)
        for name, payload in chapter_files.items():
            archive.writestr(f"OEBPS/{name}", payload)
    return path


def test_extract_epub_markdown_renders_metadata_and_chapter(tmp_path: Path) -> None:
    epub_path = _build_epub(tmp_path / "sample.epub")

    markdown = ebook.extract_epub_markdown(str(epub_path))

    assert markdown.startswith("# Test Book")
    assert "- Format: EPUB" in markdown
    assert "- Author: Ada Lovelace" in markdown
    assert "- Language: en" in markdown
    assert "## Chapter 1" in markdown
    assert "# Chapter One" in markdown
    assert "Hello **EPUB** world." in markdown
    assert "- First item" in markdown
    assert "- Second item" in markdown
    assert "[Example](https://example.com)" in markdown
    assert "![Diagram](diagram.png)" in markdown
    assert "alert('hidden')" not in markdown


def test_public_ebook_entry_points_dispatch_by_extension(tmp_path: Path) -> None:
    epub_path = _build_epub(tmp_path / "sample.epub")
    expected = ebook.extract_epub_markdown(str(epub_path))

    assert ebook.extract_ebook_markdown(str(epub_path)) == expected
    assert ebook.extract_ebook_text(str(epub_path), "epub") == expected


def test_extract_epub_reports_corrupt_zip_as_readable_error(tmp_path: Path) -> None:
    broken = tmp_path / "broken.epub"
    broken.write_bytes(b"PK\x03\x04 this is not a valid zip container")

    with pytest.raises(RuntimeError, match="Invalid EPUB ZIP container") as exc_info:
        ebook.extract_epub_markdown(str(broken))

    assert "Traceback" not in str(exc_info.value)


def test_extract_epub_reports_non_book_zip_as_readable_error(tmp_path: Path) -> None:
    not_a_book = tmp_path / "not-a-book.epub"
    with zipfile.ZipFile(not_a_book, "w") as archive:
        archive.writestr("notes.txt", "plain text, no OPF package")

    with pytest.raises(RuntimeError, match="Failed to parse EPUB") as exc_info:
        ebook.extract_epub_markdown(str(not_a_book))

    assert "Traceback" not in str(exc_info.value)


def test_extract_epub_reports_missing_file_and_unsupported_format(tmp_path: Path) -> None:
    missing = tmp_path / "missing.epub"
    with pytest.raises(RuntimeError, match="Failed to inspect ebook"):
        ebook.extract_ebook_markdown(str(missing))

    directory = tmp_path / "folder.epub"
    directory.mkdir()
    with pytest.raises(RuntimeError, match="not a file"):
        ebook.extract_ebook_markdown(str(directory))

    valid = _build_epub(tmp_path / "valid.epub")
    with pytest.raises(RuntimeError, match="Unsupported ebook format"):
        ebook.extract_ebook_text(str(valid), "azw")


def test_extract_epub_with_non_utf8_chapter_fails_cleanly(tmp_path: Path) -> None:
    # The chapter is Latin-1 while the extractor decodes chapter HTML as UTF-8.
    # The current contract is a readable RuntimeError rather than a raw
    # UnicodeDecodeError; there is no lossy fallback, so the whole book aborts.
    latin1_chapter = b"<html><body><p>caf\xe9 au lait</p></body></html>"
    epub_path = _build_epub(
        tmp_path / "latin1.epub",
        chapters={"chapter1.xhtml": latin1_chapter},
    )

    with pytest.raises(RuntimeError, match="Failed to convert ebook HTML to text") as exc_info:
        ebook.extract_epub_markdown(str(epub_path))

    assert "UnicodeDecodeError" not in type(exc_info.value).__name__
    assert "Traceback" not in str(exc_info.value)
