"""Unit tests for the pure helpers in ``commands/search.py``.

These cover the retrieval primitives that every project search depends on:
query tokenization/stop words, filename handling, RRF fusion, graph quota and
aliases, and keyword scoring with snippet generation.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from llm_wiki_server.commands import search

# ── tokenization helpers ─────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("char", "expected"),
    [
        (" ", True),
        ("\t", True),
        ("/", True),
        ("-", True),
        ("，", True),
        ("。", True),
        ("a", False),
        ("知", False),
    ],
)
def test_is_query_separator(char: str, expected: bool) -> None:
    assert search._is_query_separator(char) is expected


@pytest.mark.parametrize(
    ("token", "expected"),
    [
        ("the", True),
        ("is", True),
        ("的", True),
        ("什么", True),
        ("agent", False),
        ("图谱", False),
    ],
)
def test_is_stop_word(token: str, expected: bool) -> None:
    assert search._is_stop_word(token) is expected


@pytest.mark.parametrize(
    ("path", "expected"),
    [
        ("wiki/concepts/agent-runtime.md", "agent-runtime.md"),
        ("wiki\\concepts\\agent-runtime.md", "agent-runtime.md"),
        ("overview.md", "overview.md"),
    ],
)
def test_file_name_uses_posix_basename(path: str, expected: str) -> None:
    assert search._file_name(path) == expected


def test_tokenize_query_splits_lowercases_dedupes_and_drops_stop_words() -> None:
    assert search.tokenize_query("The Agent-Runtime, the agent runtime!") == [
        "agent",
        "runtime",
    ]


def test_tokenize_query_expands_cjk_tokens_into_bigrams_and_single_chars() -> None:
    tokens = search.tokenize_query("项目的图谱")
    assert {
        "项目",
        "目的",
        "的图",
        "图谱",
        "项",
        "目",
        "图",
        "谱",
        "项目的图谱",
    } <= set(tokens)
    # Stop words and one-character Latin tokens never survive tokenization.
    assert "的" not in tokens
    assert search.tokenize_query("a an is to") == []


# ── RRF fusion ───────────────────────────────────────────────────────────


def _result(path: str, *, score: float = 0.0) -> search.SearchResult:
    return search.SearchResult(
        path=path,
        title="Title",
        snippet="",
        title_match=False,
        score=score,
        images=[],
    )


def test_apply_rrf_scores_handles_empty_result_list() -> None:
    results: list[search.SearchResult] = []
    search._apply_rrf_scores(results, {}, {}, {}, {})
    assert results == []


def test_apply_rrf_scores_single_path_sums_token_and_vector_ranks() -> None:
    result = _result("wiki/concepts/agent-runtime.md")
    search._apply_rrf_scores(
        [result],
        token_rank={"wiki/concepts/agent-runtime.md": 1},
        vector_rank={"concepts/agent-runtime": 1},
        vector_scores={"concepts/agent-runtime": 0.75},
        legacy_page_paths={},
    )
    assert result.score == pytest.approx(2.0 / (search.RRF_K + 1.0))
    assert result.vector_score == 0.75


def test_apply_rrf_scores_accumulates_multiple_paths_for_the_same_document() -> None:
    first = _result("wiki/guide.md")
    second = _result("wiki/concepts/guide.md")
    search._apply_rrf_scores(
        [first, second],
        token_rank={"wiki/guide.md": 2, "wiki/concepts/guide.md": 1},
        vector_rank={"guide": 3, "concepts/guide": 1},
        vector_scores={"guide": 0.1, "concepts/guide": 0.9},
        legacy_page_paths={},
    )
    assert first.score == pytest.approx(1.0 / (search.RRF_K + 2) + 1.0 / (search.RRF_K + 3))
    assert second.score == pytest.approx(1.0 / (search.RRF_K + 1) + 1.0 / (search.RRF_K + 1))
    assert first.vector_score == pytest.approx(0.1)
    assert second.vector_score == pytest.approx(0.9)


def test_apply_rrf_scores_respects_k_boundary_and_legacy_fallback() -> None:
    ranked = _result("wiki/concepts/guide.md")
    search._apply_rrf_scores(
        [ranked],
        token_rank={"wiki/concepts/guide.md": 60},
        vector_rank={"guide": 1},
        vector_scores={"guide": 0.5},
        legacy_page_paths={"guide": "wiki/concepts/guide.md"},
    )
    # Legacy vector ranks are keyed by the file stem when the page path matches.
    assert ranked.score == pytest.approx(1.0 / (search.RRF_K + 60) + 1.0 / (search.RRF_K + 1))
    assert ranked.vector_score == pytest.approx(0.5)

    unmatched = _result("wiki/other.md")
    search._apply_rrf_scores(
        [unmatched],
        token_rank={},
        vector_rank={"guide": 1},
        vector_scores={"guide": 0.5},
        legacy_page_paths={"guide": "wiki/concepts/guide.md"},
    )
    assert unmatched.score == 0.0
    assert unmatched.vector_score is None


# ── graph quota and aliases ──────────────────────────────────────────────


@pytest.mark.parametrize(
    ("limit", "vector_hits", "expected"),
    [
        (0, 0, 0),
        (1, 0, 0),
        (2, 0, 1),
        (10, 0, 3),
        (10, 5, 3),
        (10, 10, 2),
        (50, 0, 15),
        (50, 50, 8),
    ],
)
def test_graph_result_quota_uses_ratio_bounds(limit: int, vector_hits: int, expected: int) -> None:
    assert search.graph_result_quota(limit, vector_hits) == expected


def test_graph_result_quota_sum_stays_within_limit() -> None:
    for limit in range(0, 51):
        for vector_hits in (0, 1, limit // 2, limit, limit * 2):
            quota = search.graph_result_quota(limit, vector_hits)
            if limit < 2:
                assert quota == 0
            else:
                assert 1 <= quota <= limit - 1


def test_graph_result_quota_ignores_zero_degree_nodes() -> None:
    assert all(search.graph_result_quota(limit, 0) <= limit - 1 for limit in range(2, 21))

    pages = {
        "wiki/a.md": search.GraphPage("wiki/a.md", "A", ["B"], "alpha"),
        "wiki/b.md": search.GraphPage("wiki/b.md", "B", ["A"], "beta"),
        "wiki/isolated.md": search.GraphPage("wiki/isolated.md", "Isolated", [], "alone"),
    }
    ranked = [_result("wiki/a.md")]
    graph_hits = search._blend_graph_results(
        ranked,
        pages,
        limit=10,
        vector_hits=0,
        include_content=False,
    )
    assert graph_hits == 1
    assert [result.path for result in ranked] == ["wiki/a.md", "wiki/b.md"]
    assert "wiki/isolated.md" not in [result.path for result in ranked]


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("Wiki/Concepts/Agent Runtime.md#History", "wiki/concepts/agent-runtime"),
        ("Agent Runtime", "agent-runtime"),
        ("wiki\\concepts\\Tool Registry.md", "wiki/concepts/tool-registry"),
        ("  UPPER  ", "upper"),
        ("Title.md #anchor", "title"),
    ],
)
def test_normalize_graph_alias_folds_case_spaces_and_anchors(value: str, expected: str) -> None:
    assert search.normalize_graph_alias(value) == expected


def test_graph_aliases_folds_titles_paths_and_stems() -> None:
    pages = {
        "wiki/concepts/agent-runtime.md": search.GraphPage(
            path="wiki/concepts/agent-runtime.md",
            title="Agent Runtime",
            links=[],
            content="",
        )
    }
    aliases = search.graph_aliases(pages)
    for alias in (
        "wiki/concepts/agent-runtime.md",
        "concepts/agent-runtime.md",
        "agent-runtime",
        "Agent Runtime",
        "AGENT RUNTIME",
    ):
        assert aliases[search.normalize_graph_alias(alias)] == "wiki/concepts/agent-runtime.md"


# ── keyword scoring ──────────────────────────────────────────────────────


def test_score_file_returns_none_when_nothing_matches(tmp_path: Path) -> None:
    path = tmp_path / "wiki" / "other.md"
    result = search._score_file(
        str(tmp_path),
        path,
        "# Other\n\nalpha beta gamma\n",
        ["zebra"],
        "zebra",
        "zebra",
        False,
    )
    assert result is None


def test_score_file_applies_filename_phrase_and_token_bonuses(tmp_path: Path) -> None:
    content = "# Graph Guide\n\nA graph guide about graph traversal.\n"
    path = tmp_path / "wiki" / "graph.md"
    result = search._score_file(
        str(tmp_path),
        path,
        content,
        ["graph"],
        "graph",
        "graph",
        False,
    )
    assert result is not None
    assert result.path == "wiki/graph.md"
    assert result.title == "Graph Guide"
    assert result.title_match is True
    assert result.content is None
    expected = (
        search.FILENAME_EXACT_BONUS
        + search.PHRASE_IN_TITLE_BONUS
        + 3 * search.PHRASE_IN_CONTENT_PER_OCC
        + search.TITLE_TOKEN_WEIGHT
        + search.CONTENT_TOKEN_WEIGHT
    )
    assert result.score == pytest.approx(expected)


def test_score_file_tracks_token_only_match_and_optional_content(tmp_path: Path) -> None:
    content = "# Graph Notes\n\nTraversal basics.\n"
    path = tmp_path / "wiki" / "notes.md"
    result = search._score_file(
        str(tmp_path),
        path,
        content,
        ["graph", "traversal"],
        "graph traversal",
        "graph traversal",
        True,
    )
    assert result is not None
    assert result.title_match is True
    assert result.score == pytest.approx(
        search.TITLE_TOKEN_WEIGHT + 2 * search.CONTENT_TOKEN_WEIGHT
    )
    assert result.content == content


# ── snippets ─────────────────────────────────────────────────────────────


def test_build_snippet_centers_the_window_and_truncates_both_ends() -> None:
    content = "a" * 100 + "needle" + "b" * 100
    snippet = search.build_snippet(content, "needle")
    assert snippet.startswith("...")
    assert snippet.endswith("...")
    assert snippet[3:-3] == content[20:186]
    assert "needle" in snippet


def test_build_snippet_omits_leading_ellipsis_at_document_start() -> None:
    content = "needle " + "b" * 200
    snippet = search.build_snippet(content, "needle")
    assert snippet.startswith("needle")
    assert not snippet.startswith("...")
    assert snippet.endswith("...")


def test_build_snippet_without_match_starts_at_zero_and_flattens_newlines() -> None:
    content = "Hello\nworld"
    assert search.build_snippet(content, "missing") == "Hello world"
    assert search.build_snippet("", "anything") == ""


def test_build_snippet_preserves_cjk_boundaries() -> None:
    content = "中文内容" * 30 + "知识图谱" + "后续内容" * 30
    snippet = search.build_snippet(content, "知识图谱")
    assert "知识图谱" in snippet
    assert "\ufffd" not in snippet
    assert snippet.startswith("...")
    assert snippet.endswith("...")
    assert snippet[3:-3] == content[40:204]


def test_build_snippet_handles_english_query_in_chinese_text() -> None:
    content = "中文内容" * 60 + " Graph Theory " + "英文内容" * 60
    snippet = search.build_snippet(content, "graph")
    assert "Graph Theory" in snippet
    assert "\ufffd" not in snippet
