"""Unit tests for the ingest inbox command-arrival notification."""

from __future__ import annotations

import asyncio

import pytest

from llm_wiki_server.http import ingest as ingest_routes


def test_bump_increments_version_and_wakes_waiters() -> None:
    async def scenario() -> None:
        assert await ingest_routes._wait_inbox_notify(-1, 0.0) == (
            ingest_routes._inbox_notify_version
        )

        version = ingest_routes._inbox_notify_version
        waiter = asyncio.create_task(ingest_routes._wait_inbox_notify(version, 5.0))
        await asyncio.sleep(0.01)
        assert not waiter.done()
        bumped = ingest_routes._bump_inbox_notify()
        result = await asyncio.wait_for(waiter, timeout=1.0)
        assert result == bumped
        assert bumped > version

    asyncio.run(scenario())


def test_wait_resolves_on_timeout_without_a_command() -> None:
    async def scenario() -> None:
        since = ingest_routes._inbox_notify_version
        result = await ingest_routes._wait_inbox_notify(since, 0.05)
        assert result == since
        # No leaked waiter futures after the timed-out long poll.
        assert ingest_routes._inbox_notify_waiters == set()

    asyncio.run(scenario())


def test_wait_fast_path_returns_current_version() -> None:
    async def scenario() -> None:
        # A version already above ``since`` never blocks.
        version = ingest_routes._inbox_notify_version
        result = await ingest_routes._wait_inbox_notify(version - 1, 5.0)
        assert result == version

    asyncio.run(scenario())


def _fake_json_body(payload: dict):
    async def read_body(_request) -> dict:
        return payload
    return read_body


def test_post_command_bumps_the_version(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    """The command endpoint is what triggers the worker's long-poll wake."""

    async def scenario() -> None:
        before = ingest_routes._inbox_notify_version
        project = {"path": str(tmp_path), "id": "p1"}
        monkeypatch.setattr(
            ingest_routes, "_resolve_project", lambda request, project_id: project,
        )

        class FakeInbox:
            def append(self, command, key):
                return {"commandId": key}

        monkeypatch.setattr(ingest_routes, "_inbox", lambda project: FakeInbox())
        monkeypatch.setattr(
            ingest_routes, "_json_body",
            _fake_json_body({"type": "enqueue", "tasks": []}),
        )
        await ingest_routes.ingest_post_command(object(), "p1")
        assert ingest_routes._inbox_notify_version > before
        # A waiter started before the append resolves without waiting.
        assert await ingest_routes._wait_inbox_notify(before, 5.0) > before

    asyncio.run(scenario())
