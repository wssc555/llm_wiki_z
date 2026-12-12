#!/usr/bin/env python3
"""Dual-track contract diff: Rust ``llm-wiki-server`` vs the Python rewrite.

The migration switches the WebUI from the Rust service to the Python one. The
only safe way to make that switch is to run the *same* request checklist
against both services and compare status codes and envelope keys — the Rust
binary is the contract, the Python service is the implementation under test.

Usage
-----
    # checklist against one service
    uv run python scripts/contract_diff.py --base-url http://127.0.0.1:19829 \\
        --token "$LLM_WIKI_API_TOKEN" --project /path/to/project

    # side-by-side diff (Rust 19828 vs Python 19829)
    uv run python scripts/contract_diff.py \\
        --rust-url http://127.0.0.1:19828 \\
        --python-url http://127.0.0.1:19829 \\
        --token "$LLM_WIKI_API_TOKEN" --project /path/to/project

Exit code is 1 when a check fails on the Python side or when the two services
disagree, so CI can gate the switch on it.
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from dataclasses import dataclass
from typing import Any

import httpx


@dataclass(slots=True)
class Check:
    name: str
    method: str
    path: str
    json_body: dict[str, Any] | None = None
    expect: int | None = None
    headers: dict[str, str] | None = None
    #: Keys that must exist in the JSON envelope.
    envelope: tuple[str, ...] = ()
    note: str = ""
    #: When False the request is sent without the API token on purpose.
    authenticated: bool = True


def _checks(project: str) -> list[Check]:
    # A unique page per run keeps the create/create-only/overwrite triple
    # idempotent: the "create" step must really create.
    stamp = time.strftime("%Y%m%d%H%M%S")
    page = f"wiki/queries/contract-check-{stamp}.md"
    return [
        Check("health", "GET", "/health", expect=200, envelope=("ok", "status")),
        Check("api health", "GET", "/api/v1/health", expect=200, envelope=("ok", "agent")),
        Check(
            "state without token",
            "GET",
            "/api/v1/state",
            expect=401,
            authenticated=False,
        ),
        Check("state", "GET", "/api/v1/state", expect=200, envelope=("ok",)),
        Check(
            "state put",
            "PUT",
            "/api/v1/state",
            json_body={"contractDiff": {"probe": True}},
            expect=200,
            envelope=("ok",),
        ),
        Check("projects", "GET", "/api/v1/projects", expect=200, envelope=("ok", "projects")),
        Check("project files", "GET", "/api/v1/projects/current/files", expect=200),
        Check("project graph", "GET", "/api/v1/projects/current/graph", expect=200),
        Check(
            "page write (create)",
            "POST",
            "/api/v1/projects/current/pages/write",
            json_body={"path": page, "content": "# Contract check\n\nprobe\n"},
            expect=200,
            envelope=("ok",),
        ),
        Check(
            "page write (create-only)",
            "POST",
            "/api/v1/projects/current/pages/write",
            json_body={"path": page, "content": "# Contract check\n\nprobe2\n"},
            expect=409,
        ),
        Check(
            "page write (overwrite)",
            "POST",
            "/api/v1/projects/current/pages/write",
            json_body={"path": page, "content": "# Contract check\n\nprobe3\n", "allowOverwrite": True},
            expect=200,
        ),
        Check(
            "page embed (no embedding config)",
            "POST",
            "/api/v1/projects/current/pages/embed",
            json_body={"path": page},
            expect=None,
            note="400 without an embedding provider, 200 with one",
        ),
        Check(
            "search",
            "POST",
            "/api/v1/projects/current/search",
            json_body={"query": "contract", "topK": 3},
            expect=200,
            envelope=("ok", "results"),
        ),
        Check("sources rescan", "POST", "/api/v1/projects/current/sources/rescan", expect=200),
        Check(
            "chat without token",
            "POST",
            "/api/v1/projects/current/chat",
            json_body={"message": "hi"},
            expect=401,
            authenticated=False,
        ),
        Check(
            "chat",
            "POST",
            "/api/v1/projects/current/chat",
            json_body={"message": "contract probe", "sessionId": "contract-diff"},
            expect=None,
            note="200 with a generator, 502 without one",
        ),
        Check(
            "chat cancel",
            "POST",
            "/api/v1/projects/current/chat/contract-diff/cancel",
            expect=200,
            envelope=("ok", "cancelled"),
        ),
        Check("fs stat without path", "GET", "/api/v1/fs/stat", expect=400),
        Check("raw file without path", "GET", "/api/v1/files/raw", expect=400),
        Check("proxy without url", "POST", "/api/v1/proxy", json_body={}, expect=400),
        Check("method not allowed", "HEAD", "/api/v1/state", expect=405),
        Check("unknown route", "GET", "/api/v1/not-a-route", expect=404),
    ]


def _probe(
    client: httpx.Client, check: Check, token: str | None, project: str | None
) -> dict[str, Any]:
    headers = dict(check.headers or {})
    if token and check.authenticated:
        headers["x-llm-wiki-token"] = token
    path = check.path
    if project and "{project}" in path:
        path = path.replace("{project}", project)
    try:
        response = client.request(
            check.method,
            path,
            json=check.json_body,
            headers=headers,
            timeout=30.0,
        )
    except httpx.HTTPError as err:
        return {"status": 0, "error": str(err), "envelope": []}
    envelope: list[str] = []
    try:
        payload = response.json()
    except ValueError:
        payload = None
    if isinstance(payload, dict):
        envelope = sorted(payload.keys())
    return {"status": response.status_code, "envelope": envelope, "error": None}


def _probe_sse(client: httpx.Client, token: str | None) -> dict[str, Any]:
    headers = {"accept": "text/event-stream"}
    if token:
        headers["x-llm-wiki-token"] = token
    try:
        with client.stream("GET", "/api/v1/events", headers=headers, timeout=15.0) as response:
            first = next(response.iter_text(), "")
            return {
                "status": response.status_code,
                "keepalive": ": keepalive" in first or "event:" in first,
                "error": None,
            }
    except (httpx.HTTPError, StopIteration) as err:
        return {"status": 0, "keepalive": False, "error": str(err)}


def run(url: str, token: str | None, project: str | None) -> list[tuple[Check, dict[str, Any]]]:
    results: list[tuple[Check, dict[str, Any]]] = []
    with httpx.Client(base_url=url, trust_env=False) as client:
        for check in _checks(project or ""):
            results.append((check, _probe(client, check, token, project)))
        results.append((Check("events (SSE)", "GET", "/api/v1/events"), _probe_sse(client, token)))
    return results


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base-url", help="run the checklist against a single service")
    parser.add_argument("--rust-url", help="Rust service (contract) base URL")
    parser.add_argument("--python-url", help="Python service (implementation under test) base URL")
    parser.add_argument("--token", default=None, help="API token (``x-llm-wiki-token``)")
    parser.add_argument("--project", default=None, help="project path to open before the checks")
    parser.add_argument("--json", action="store_true", help="emit machine-readable JSON")
    args = parser.parse_args(argv)

    if not args.base_url and not (args.rust_url and args.python_url):
        parser.error("pass --base-url or both --rust-url and --python-url")

    if args.project:
        _open_project(args.base_url or args.python_url, args.token, args.project)

    left = run(args.rust_url, args.token, args.project) if args.rust_url else None
    right = run(args.base_url or args.python_url, args.token, args.project)

    failures = 0
    diffs = 0
    rows: list[dict[str, Any]] = []
    for index, (check, result) in enumerate(right):
        other = left[index][1] if left else None
        expected = check.expect
        ok = True
        if expected is not None and result["status"] != expected:
            ok = False
        if check.envelope and not all(key in result["envelope"] for key in check.envelope):
            ok = False
        differs = other is not None and other["status"] != result["status"]
        if differs:
            diffs += 1
        if not ok:
            failures += 1
        rows.append(
            {
                "check": check.name,
                "expected": expected,
                "python": result["status"],
                "rust": other["status"] if other else None,
                "ok": ok,
                "diff": differs,
                "note": check.note,
                "error": result["error"],
            }
        )

    if args.json:
        print(json.dumps({"rows": rows, "failures": failures, "diffs": diffs}, indent=2))
    else:
        header = f"{'check':<32} {'expect':>7} {'python':>7}"
        if left:
            header += f" {'rust':>7}"
        print(header)
        print("-" * len(header))
        for row in rows:
            expect = "-" if row["expected"] is None else str(row["expected"])
            line = f"{row['check']:<32} {expect:>7} {row['python']:>7}"
            if left:
                line += f" {row['rust']:>7}"
            line += "  OK" if row["ok"] else "  FAIL"
            if row["diff"]:
                line += "  DIFF"
            print(line)
            if row["note"]:
                print(f"{'':<32} note: {row['note']}")
            if row["error"]:
                print(f"{'':<32} error: {row['error']}")
        print()
        print(f"failures: {failures}, cross-service diffs: {diffs}")

    return 1 if failures or diffs else 0


def _open_project(base_url: str, token: str | None, project: str) -> None:
    headers = {"content-type": "application/json"}
    if token:
        headers["x-llm-wiki-token"] = token
    with httpx.Client(base_url=base_url, trust_env=False, timeout=30.0) as client:
        for _ in range(3):
            try:
                response = client.post(
                    "/api/v1/projects/open", json={"path": project}, headers=headers
                )
            except httpx.HTTPError:
                time.sleep(0.5)
                continue
            if response.status_code == 200:
                return
            # A project needs ``schema.md``; retrying gives the file watcher a
            # moment to settle before the checks run.
            time.sleep(0.5)
    print(f"warning: could not open project {project}", file=sys.stderr)


if __name__ == "__main__":
    raise SystemExit(main())
