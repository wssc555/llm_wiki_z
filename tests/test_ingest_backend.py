"""Control-plane recovery, fencing and lifecycle regressions without spawning Node."""
from __future__ import annotations

import concurrent.futures
import json
import subprocess
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from llm_wiki_server import config, ingest_leases, ingest_worker
from llm_wiki_server.events import EventBus
from llm_wiki_server.http import create_app, security
from llm_wiki_server.ingest_inbox import IngestInbox
from llm_wiki_server.wiki_pages import write_wiki_page_verified


class FakeProcess:
    stdout = None
    pid = 101

    def __init__(self):
        self.exited = threading.Event()
        self.terminated = False

    def poll(self):
        return 0 if self.exited.is_set() else None

    def wait(self, timeout=None):
        if not self.exited.wait(timeout):
            raise subprocess.TimeoutExpired("fake-node", timeout)
        return 0

    def terminate(self):
        self.terminated = True
        self.exited.set()

    def kill(self):
        self.exited.set()


@pytest.fixture
def backend(tmp_path, monkeypatch):
    project = tmp_path / "project"
    project.mkdir()
    (project / "wiki").mkdir()
    state = {"projectRegistry": {"p": {"path": str(project), "name": "Test"}}}
    (tmp_path / "app-state.json").write_text(json.dumps(state), encoding="utf-8")
    config.invalidate_app_state_cache()
    settings = config.Settings(data_dir=tmp_path, web_token="ordinary-api-token")
    app = create_app(settings)
    manager = app.state.ingest_worker
    proc = FakeProcess()
    manager._credential = "internal-token"
    manager._instance_id = "worker-1"
    manager._generation = 1
    manager._proc = proc
    headers = {"x-llm-wiki-worker-token": "internal-token",
               "x-llm-wiki-worker-instance": "worker-1",
               "x-llm-wiki-worker-generation": "1"}
    client = TestClient(app)
    yield client, project, manager, headers
    manager._proc = None
    config.invalidate_app_state_cache()


def test_inbox_serializes_distinct_instances_and_retains_keys(tmp_path):
    def append(index):
        return IngestInbox(tmp_path).append({"type": "pause"}, f"key-{index % 8}")

    with concurrent.futures.ThreadPoolExecutor(max_workers=12) as pool:
        results = list(pool.map(append, range(80)))
    assert len({result["commandId"] for result in results}) == 8
    inbox = IngestInbox(tmp_path)
    batch = inbox.read()
    assert len(batch.records) == 8
    inbox.append({"type": "resume"}, "tail")
    ids = [record.command_id for record in batch.records]
    remaining = inbox.ack(batch.next_offset, ids)
    assert remaining > 0
    # Lost acknowledgement response must not delete a newly appended command.
    assert inbox.ack(batch.next_offset, ids) == remaining
    assert [record.idempotency_key for record in inbox.read().records] == ["tail"]
    assert inbox.append({"type": "pause"}, "key-0")["duplicate"] is True


def test_inbox_recovers_append_before_key_checkpoint_and_ack(tmp_path, monkeypatch):
    inbox = IngestInbox(tmp_path)
    save = inbox._save_keys
    monkeypatch.setattr(inbox, "_save_keys", lambda keys: (_ for _ in ()).throw(OSError("crash")))
    with pytest.raises(OSError):
        inbox.append({"type": "pause"}, "stable")
    batch = inbox.read()
    monkeypatch.setattr(inbox, "_save_keys", save)
    inbox.ack(batch.next_offset, [record.command_id for record in batch.records])
    assert inbox.append({"type": "pause"}, "stable") == {
        "commandId": batch.records[0].command_id, "duplicate": True,
    }


def test_inbox_rejects_partial_ack_and_quarantines_corruption(tmp_path):
    inbox = IngestInbox(tmp_path)
    inbox.append({"type": "pause"}, "one")
    before = inbox.path.read_bytes()
    with pytest.raises(ValueError):
        inbox.ack(5)
    assert inbox.path.read_bytes() == before
    with inbox.path.open("ab") as handle:
        handle.write(b'{"bad":')
    result = inbox.read()
    assert result.corrupt
    assert result.quarantine_path and Path(result.quarantine_path).exists()
    with pytest.raises(RuntimeError):
        IngestInbox(tmp_path).append({"type": "resume"}, "two")


def test_worker_auth_shutdown_and_stale_generation(backend):
    client, _, manager, headers = backend
    assert client.get("/api/v1/ingest/worker/session", headers=headers).status_code == 200
    forged = {**headers, "x-llm-wiki-worker-generation": "0"}
    assert client.get("/api/v1/ingest/worker/session", headers=forged).status_code == 401
    assert client.get("/api/v1/ingest/worker/session", headers={
        "x-llm-wiki-token": "ordinary-api-token",
    }).status_code == 401
    manager._stop_event.set()
    assert client.get("/api/v1/ingest/worker/session", headers=headers).json()["shutdown"] is True
    assert client.post("/api/v1/ingest/worker/heartbeat", headers=headers, json={}).status_code == 401


def test_queue_legacy_backup_corruption_and_project_status(backend):
    client, root, manager, _ = backend
    headers = {"x-llm-wiki-token": "ordinary-api-token"}
    queue = root / ".llm-wiki/ingest-queue.json"
    queue.parent.mkdir()
    queue.write_text('[{"id":"legacy"}]', encoding="utf-8")
    assert client.get("/api/v1/projects/p/ingest/queue", headers=headers).json()["queue"] == [{"id": "legacy"}]
    queue.write_text("broken", encoding="utf-8")
    assert client.get("/api/v1/projects/p/ingest/queue", headers=headers).status_code == 409
    assert client.get("/api/v1/projects/p/ingest/status", headers=headers).json()["status"]["queueCorrupt"]
    backup = queue.with_name(queue.name + ".bak")
    backup.write_text('{"revision":8,"tasks":[]}', encoding="utf-8")
    assert client.get("/api/v1/projects/p/ingest/queue", headers=headers).json()["recovered"]
    queue.write_text('{"revision":9,"paused":true,"tasks":[]}', encoding="utf-8")
    manager.heartbeat({"projectId": "other", "revision": 500, "paused": False})
    status = client.get("/api/v1/projects/p/ingest/status", headers=headers).json()["status"]
    assert status["revision"] == 9 and status["paused"] is True
    assert status.get("projectId") in (None, "p")


def test_config_revision_commands_and_scheduled_status(backend):
    client, _, _, worker = backend
    auth = {"x-llm-wiki-token": "ordinary-api-token"}
    first = client.put("/api/v1/state", headers=auth, json={"test": 1}).json()
    second = client.put("/api/v1/state", headers=auth, json={"test": 2}).json()
    assert second["configRevision"] > first["configRevision"]
    assert client.get("/api/v1/ingest/config", headers=worker).json()["configRevision"] == second["configRevision"]
    assert client.post("/api/v1/projects/p/ingest/commands", headers=auth,
                       json={"type": "bogus"}).status_code == 400
    assert client.post("/api/v1/projects/p/ingest/commands", headers=auth,
                       json={"type": "setLimit", "n": -1}).status_code == 400
    assert client.put("/api/v1/projects/p/scheduled-import/config", headers=auth,
                      json={"enabled": "yes"}).status_code == 400
    result = client.post("/api/v1/projects/p/ingest/worker-events", headers=worker, json={
        "name": "scheduled-import://status", "payload": {"projectId": "p", "lastScan": 123},
    })
    assert result.status_code == 200, result.text
    assert client.get("/api/v1/projects/p/scheduled-import/status", headers=auth).json()["status"]["lastScan"] == 123


def test_scheduled_scan_completion_cannot_overwrite_new_configuration(backend):
    client, _, _, _ = backend
    auth = {"x-llm-wiki-token": "ordinary-api-token"}
    url = "/api/v1/projects/p/scheduled-import/config"
    initial = client.put(url, headers=auth, json={
        "enabled": True, "path": "raw", "lastScan": None,
    }).json()
    changed = client.put(url, headers=auth, json={"path": "other", "lastScan": None}).json()
    stale = client.put(url, headers=auth, json={
        "lastScan": 123, "expectedConfigRevision": initial["configRevision"],
    }).json()
    assert stale["applied"] is False
    assert stale["config"]["path"] == "other" and stale["config"]["lastScan"] is None
    assert stale["configRevision"] == changed["configRevision"]
    completed = client.put(url, headers=auth, json={
        "lastScan": 456, "expectedConfigRevision": changed["configRevision"],
    }).json()
    assert completed["applied"] is True
    assert completed["config"]["lastScan"] == 456


def test_image_extraction_uses_project_paths_and_lease(backend, monkeypatch):
    from llm_wiki_server.commands import extract_images

    client, root, _, worker = backend
    source = root / "raw.docx"
    source.write_bytes(b"placeholder")
    saved = extract_images.SavedImage(index=1, mime_type="image/png", page=None,
                                     width=100, height=100, rel_path="wiki/media/img-1.png",
                                     abs_path=str(root / "wiki/media/img-1.png"), sha256="digest")
    calls = []

    def extract(*args):
        calls.append(args)
        return [saved]

    monkeypatch.setattr(extract_images, "extract_and_save_office_images", extract)
    url = "/api/v1/projects/p/extract-images"
    body = {"sourcePath": str(source), "destDir": "wiki/media", "relTo": str(root)}
    result = client.post(url, headers=worker, json=body)
    assert result.status_code == 200, result.text
    assert result.json()["images"] == [saved.to_dict()]
    assert calls[0][1] == root / "wiki/media"
    escape = client.post(url, headers=worker, json={**body, "destDir": "../outside"})
    assert escape.status_code == 403


def test_project_event_rejects_mismatched_project_and_bad_timestamp(backend):
    client, _, _, worker = backend
    url = "/api/v1/projects/p/ingest/worker-events"
    assert client.post(url, headers=worker, json={
        "name": "ingest://queue-updated", "payload": {"projectId": "other"},
    }).status_code == 400
    assert client.post(url, headers=worker, json={
        "name": "ingest://queue-updated", "payload": {"projectId": "p"}, "ts": "bad",
    }).status_code == 400


def test_trace_snapshots_cached_for_session_rehydration(backend):
    client, _, _, worker = backend
    url = "/api/v1/projects/p/ingest/worker-events"
    trace = {"taskId": "t1", "steps": [], "startedAt": 1}
    resp = client.post(url, headers=worker, json={
        "name": "ingest://trace",
        "payload": {"projectId": "p", "taskId": "t1", "trace": trace},
    })
    assert resp.status_code == 200
    auth = {"x-llm-wiki-token": "ordinary-api-token"}
    snapshots = client.get("/api/v1/projects/p/ingest/traces", headers=auth)
    assert snapshots.status_code == 200
    cached = snapshots.json()["traces"]
    assert len(cached) == 1
    assert cached[0]["projectId"] == "p"
    assert cached[0]["taskId"] == "t1"
    assert cached[0]["trace"] == trace
    # Unknown projects are rejected (only registered projects resolve).
    assert client.get("/api/v1/projects/other/ingest/traces", headers=auth).status_code == 404


def test_trace_cache_evicts_oldest_updated_not_stale_active_traces(backend):
    """Re-emit must move a trace to the eviction tail, or a long-running task
    would be dropped first once newer finished tasks fill the cache."""
    client, _, _, worker = backend
    url = "/api/v1/projects/p/ingest/worker-events"

    def emit(task_id: str) -> None:
        resp = client.post(url, headers=worker, json={
            "name": "ingest://trace",
            "payload": {"projectId": "p", "taskId": task_id,
                        "trace": {"taskId": task_id, "steps": []}},
        })
        assert resp.status_code == 200

    # Active task first, then 200 filler tasks; re-emit the active task once.
    emit("active")
    for i in range(200):
        emit(f"filler-{i}")
    emit("active")
    # Two more fillers push past the 200 cap: "active" was re-emit-last, so
    # the two oldest fillers must be evicted and "active" must survive.
    emit("filler-201")
    emit("filler-202")
    auth = {"x-llm-wiki-token": "ordinary-api-token"}
    ids = {item["taskId"] for item in
           client.get("/api/v1/projects/p/ingest/traces", headers=auth).json()["traces"]}
    assert "active" in ids
    assert "filler-0" not in ids and "filler-1" not in ids
    assert "filler-202" in ids


def test_lease_fences_http_and_direct_agent_writes(backend):
    client, root, _, worker = backend
    auth = {"x-llm-wiki-token": "ordinary-api-token"}
    acquired = client.post("/api/v1/projects/p/ingest/lease", headers=worker,
                           json={"holder": "worker"})
    token = acquired.json()["token"]
    target = root / "wiki/page.md"
    denied = client.put("/api/v1/fs/text", headers=auth,
                        params={"path": str(target)}, content="blocked")
    assert denied.status_code == 409, denied.text
    with pytest.raises(ingest_leases.LeaseConflict):
        write_wiki_page_verified(str(root), "wiki/page.md", "blocked", True)
    written = client.put("/api/v1/fs/text", headers={**worker, "x-llm-wiki-lease": token},
                         params={"path": str(target)}, content="worker write")
    assert written.status_code == 200, written.text
    deleted = client.delete("/api/v1/fs", headers=auth, params={"path": str(target)})
    assert deleted.status_code == 409
    assert client.request("DELETE", "/api/v1/projects/p/ingest/lease", headers=worker,
                         json={"token": token}).status_code == 200
    expired = client.put("/api/v1/fs/text", headers={**worker, "x-llm-wiki-lease": token},
                         params={"path": str(target)}, content="stale")
    assert expired.status_code == 409
    assert target.read_text(encoding="utf-8") == "worker write"


def test_file_sync_start_does_not_take_or_fence_the_project_lease(backend, monkeypatch):
    """The WebUI refresh path must not hold the lease across the whole rescan:
    a synchronous /file-sync/start used to fence every ingest-task start
    behind it, failing queued tasks with "locked by another writer"."""
    client, root, _, worker = backend
    from llm_wiki_server.commands import file_sync

    acquired = client.post("/api/v1/projects/p/ingest/lease", headers=worker,
                           json={"holder": "worker"})
    token = acquired.json()["token"]
    monkeypatch.setattr(
        file_sync, "start_project_file_watcher",
        lambda *args, **kwargs: {"queue": {"tasks": []}, "changedTasks": []},
    )
    auth = {**worker, "x-llm-wiki-lease": token}
    started = client.post("/api/v1/projects/p/file-sync/start", headers=auth, json={})
    assert started.status_code == 200, started.text
    status = ingest_leases.status(root)
    assert status["held"] and status["holder"] == "worker"


def test_worker_requests_are_exempt_from_the_rate_limiter(backend):
    client, _, _, worker = backend
    for _ in range(150):
        response = client.get("/api/v1/projects", headers=worker)
        assert response.status_code == 200, response.text


def test_browser_requests_still_hit_the_rate_limiter(backend):
    client, _, _, _ = backend
    now = [0.0]

    def clock() -> float:
        now[0] += 0.001
        return now[0]

    client.app.state.limiter = security.RateLimiter(clock=clock)
    auth = {"x-llm-wiki-token": "ordinary-api-token"}
    codes = [client.get("/api/v1/projects", headers=auth).status_code for _ in range(121)]
    assert codes[:120] == [200] * 120
    assert codes[120] == 429


def test_generation_cannot_renew_old_lease(tmp_path):
    ingest_leases.acquire(tmp_path, holder="worker", instance_id="one", generation=1)
    with pytest.raises(ingest_leases.LeaseConflict):
        ingest_leases.acquire(tmp_path, holder="worker", instance_id="one", generation=2)
    with pytest.raises(ValueError):
        ingest_leases.acquire(tmp_path, holder="bad", ttl_s=float("nan"))


def test_new_ingest_worker_generation_replaces_its_stale_lease(tmp_path):
    ingest_leases.acquire(
        tmp_path, holder="ingest-worker:p", instance_id="one", generation=1,
    )

    replacement = ingest_leases.acquire(
        tmp_path, holder="ingest-worker:p", instance_id="one", generation=2,
    )

    assert replacement != ""
    assert ingest_leases.status(tmp_path)["generation"] == 2


def test_spawn_credentials_rotate_and_stop_reaps(tmp_path, monkeypatch):
    script = tmp_path / "dist-worker/index.mjs"
    script.parent.mkdir()
    script.write_text("", encoding="utf-8")
    manager = ingest_worker.IngestWorkerManager(SimpleNamespace(port=123, data_dir=tmp_path),
                                               EventBus(), app_root=tmp_path)
    children = []
    environments = []

    def spawn(*args, **kwargs):
        environments.append(kwargs["env"])
        process = FakeProcess()
        children.append(process)
        return process

    monkeypatch.setattr(ingest_worker.shutil, "which", lambda _: "node")
    monkeypatch.setattr(ingest_worker.subprocess, "Popen", spawn)
    assert manager._spawn()
    previous = environments[-1]
    manager.heartbeat({"workerOnline": False, "shutdown": True})
    assert manager.status()["workerOnline"] is True
    assert manager.status()["shutdown"] is False
    children[-1].exited.set()
    assert manager.status()["workerOnline"] is False
    assert manager._spawn()
    assert not manager.authorize(previous["LLM_WIKI_WORKER_TOKEN"],
                                 previous["LLM_WIKI_WORKER_INSTANCE_ID"], "1")
    manager.stop(timeout=0.001)
    assert children[-1].terminated
    assert manager.status()["shutdown"]


def test_missing_node_reports_unavailable(tmp_path, monkeypatch):
    manager = ingest_worker.IngestWorkerManager(SimpleNamespace(), EventBus(), app_root=tmp_path)
    monkeypatch.setattr(ingest_worker.shutil, "which", lambda _: None)
    assert not manager._spawn()
    assert manager.status()["workerUnavailable"]


def test_supervisor_backs_off_after_immediate_successful_spawns(tmp_path, monkeypatch):
    manager = ingest_worker.IngestWorkerManager(SimpleNamespace(), EventBus(), app_root=tmp_path)
    delays = []

    class Stop:
        def is_set(self):
            return False

        def wait(self, delay):
            delays.append(delay)
            return len(delays) == 3

    def spawn():
        child = FakeProcess()
        child.exited.set()
        manager._proc = child
        return True

    monkeypatch.setattr(manager, "_stop_event", Stop())
    monkeypatch.setattr(manager, "_spawn", spawn)
    manager._supervise()
    assert delays == [1, 2, 4]


def test_mutation_guard_blocks_lease_acquisition_until_commit(tmp_path):
    entered = threading.Event()
    release = threading.Event()

    def writer():
        with ingest_leases.mutation_guard(tmp_path):
            entered.set()
            release.wait(5)

    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
        writing = pool.submit(writer)
        assert entered.wait(5)
        acquiring = pool.submit(ingest_leases.acquire, tmp_path, holder="worker")
        time.sleep(0.02)
        assert not acquiring.done()
        release.set()
        writing.result(5)
        assert acquiring.result(5)


def test_vector_commit_finishes_before_generation_takeover_and_rejects_late_writer(tmp_path, monkeypatch):
    from llm_wiki_server.storage import lance

    holder = "ingest-worker:p"
    old_token = ingest_leases.acquire(tmp_path, holder=holder, instance_id="old", generation=1)
    entered = threading.Event()
    release = threading.Event()
    attempting_takeover = threading.Event()
    commits = []

    def connect(_project):
        entered.set()
        assert release.wait(5)
        return object()

    monkeypatch.setattr(lance, "connect", connect)
    monkeypatch.setattr(lance, "list_tables", lambda _db: [])
    monkeypatch.setattr(lance, "create_table", lambda _db, _name, data: commits.append(data))
    chunks = [{"chunk_index": 0, "chunk_text": "content", "heading_path": "", "embedding": [1.0, 0.0]}]

    def write(token):
        context = ingest_leases.write_token.set(token)
        try:
            return lance.upsert_chunks(tmp_path, "concepts/test", chunks)
        finally:
            ingest_leases.write_token.reset(context)

    def takeover():
        attempting_takeover.set()
        return ingest_leases.acquire(tmp_path, holder=holder, instance_id="new", generation=2)

    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
        writing = pool.submit(write, old_token)
        assert entered.wait(5)
        acquiring = pool.submit(takeover)
        assert attempting_takeover.wait(5)
        try:
            assert not acquiring.done()
        finally:
            release.set()
        assert writing.result(5) == 1
        new_token = acquiring.result(5)
    assert write(new_token) == 1
    with pytest.raises(ingest_leases.LeaseConflict, match="changed owner"):
        write(old_token)
    assert len(commits) == 2
